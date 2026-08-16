"""Built-in MCP-shaped tool server and its in-process client.

The builtin server is defined by its MCP wire behavior: JSON-RPC
requests for initialize, tools/list, and tools/call. The in-process
transport calls handle_request directly but round-trips every message
through JSON, so behavior stays identical to a future stdio transport.

The server keeps a per-session ledger of the content each file had when
it was last shown to or written by the model. Reads resolve against the
ledger so unchanged files cost one line and changed files cost a diff.
Applied patches are journaled by op key with enough state to undo them.
After a batch mutates files, registered subscribers are notified with
the changed paths before results are returned.
"""

import difflib
import json
import subprocess
from importlib.metadata import version
from pathlib import Path

from clive.patch import apply_update
from clive.patch import parse_document
from clive.patch import PatchError
from clive.undo import UndoConflict
from clive.undo import UndoManager
from clive.undo import UndoUnavailable

MAX_READ_BYTES = 200_000
DEFAULT_SHELL_TIMEOUT_SECONDS = 120
DEFAULT_MAX_SHELL_OUTPUT_BYTES = 200_000
PROTOCOL_VERSION = "2025-06-18"


class ModeError(RuntimeError):
    """A mode subscriber failure the server reports instead of raising.

    Subscribers raise it (or a subclass) for failures of their own
    machinery, such as an unstartable language server. The tool server
    converts it into an error field on the affected results so a broken
    mode degrades diagnostics without discarding file changes.
    """


FS_DESCRIPTION = (
    "Batched file operations. Send ops in order; give every op a short "
    "key that is unique across the whole session (keys from earlier fs "
    "calls stay reserved; undo refers to them) and read the per-key "
    "results.\n"
    "- op 'read' with path: returns full content on first read, "
    "'unchanged' when the file still matches what you last saw, or a "
    "unified diff of what changed since then.\n"
    "- op 'patch' with document: applies a V4A patch document "
    "(*** Begin Patch, then *** Update File:, *** Add File:, "
    "*** Delete File: sections, then *** End Patch). Hunks locate by "
    "context lines and optional @@ anchors, never line numbers. File "
    "sections apply independently and report per-file statuses.\n"
    "- op 'undo' with of: reverts the file changes made by the earlier "
    "patch op named by that key.\n"
    "- op 'diagnostics' with path: returns fresh language-server "
    "diagnostics for a supported file.\n"
    "- op 'shell' with command: runs the command through zsh in the "
    "workspace and returns merged output and the exit status. Commands "
    "have a time limit and long output is truncated with a visible "
    "marker.\n"
    "These are the only operations. Operations execute sequentially; "
    "there is no parallel operation. Prefer one batched call over many "
    "small calls."
)

FS_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "ops": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {
                        "type": "string",
                        "description": "unique short op identifier",
                    },
                    "op": {
                        "type": "string",
                        "enum": [
                            "read",
                            "patch",
                            "undo",
                            "diagnostics",
                            "shell",
                        ],
                    },
                    "path": {"type": "string"},
                    "document": {"type": "string"},
                    "of": {"type": "string"},
                    "command": {"type": "string"},
                },
                "required": ["key", "op"],
            },
        }
    },
    "required": ["ops"],
}


class BuiltinToolServer:
    def __init__(
        self,
        root,
        undo_manager: UndoManager,
        *,
        shell_timeout_seconds=DEFAULT_SHELL_TIMEOUT_SECONDS,
        max_shell_output_bytes=DEFAULT_MAX_SHELL_OUTPUT_BYTES,
    ):
        self._root = Path(root)
        self._served = {}
        self._shell_timeout_seconds = shell_timeout_seconds
        self._max_shell_output_bytes = max_shell_output_bytes
        self._undo_manager = undo_manager
        # Persisted undo entries reserve their keys, so a session resumed
        # after /restart still rejects reuse the undo op could act on.
        self._used_keys = set(undo_manager.keys())
        self._subscribers = []

    def subscribe(self, subscriber):
        self._subscribers.append(subscriber)

    def handle_request(self, request):
        response = {"jsonrpc": "2.0", "id": request.get("id")}
        method = request["method"]
        if method == "initialize":
            response["result"] = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "clive", "version": version("clive")},
            }
        elif method == "tools/list":
            response["result"] = {
                "tools": [
                    {
                        "name": "fs",
                        "description": FS_DESCRIPTION,
                        "inputSchema": FS_INPUT_SCHEMA,
                    }
                ]
            }
        elif method == "tools/call":
            response["result"] = self._call_tool(request["params"])
        else:
            response["error"] = {
                "code": -32601,
                "message": f"unknown method {method!r}",
            }
        return response

    def _call_tool(self, params):
        name = params["name"]
        if name != "fs":
            return _tool_text(f"unknown tool {name!r}", is_error=True)
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            return _argument_error("arguments must be an object")
        ops = arguments.get("ops")
        if not isinstance(ops, list):
            return _argument_error("arguments.ops must be an array")
        if not all(isinstance(op, dict) for op in ops):
            return _argument_error("every operation must be an object")
        changes = []
        results = [self._execute(op, changes) for op in ops]
        if changes:
            event = {"changes": changes}
            diagnostics = {}
            for subscriber in self._subscribers:
                try:
                    subscriber_diagnostics = subscriber.notify_changes(event)
                except ModeError as error:
                    self._report_mode_error(results, error)
                    continue
                if subscriber_diagnostics:
                    diagnostics.update(subscriber_diagnostics)
            if diagnostics:
                for result in results:
                    files = result.get("files", [])
                    relevant = {
                        path: items
                        for path, items in diagnostics.items()
                        if any(
                            str(self._resolve(file["path"])) == path
                            for file in files
                        )
                    }
                    if relevant:
                        result["diagnostics"] = relevant
        return _tool_text(
            json.dumps({"execution": "sequential", "results": results})
        )

    def _execute(self, op, changes):
        key = op.get("key")
        if not isinstance(key, str) or not key:
            return {
                "key": None,
                "status": "error",
                "reason": "every op needs a string key",
            }
        if key in self._used_keys:
            return {"key": key, "status": "error", "reason": "duplicate key"}
        self._used_keys.add(key)
        try:
            return self._dispatch(key, op, changes)
        except (OSError, ValueError, ModeError) as error:
            return {
                "key": key,
                "status": "error",
                "reason": f"{type(error).__name__}: {error}",
            }

    def _dispatch(self, key, op, changes):
        action = op.get("op")
        if action == "read":
            return self._read(key, op)
        if action == "patch":
            return self._patch(key, op, changes)
        if action == "undo":
            return self._undo(key, op, changes)
        if action == "diagnostics":
            return self._diagnostics(key, op)
        if action == "shell":
            return self._shell(key, op)
        return {
            "key": key,
            "status": "error",
            "reason": f"unknown op {action!r}",
        }

    def _report_mode_error(self, results, error):
        for result in results:
            if "files" in result:
                result["diagnostics_error"] = str(error)

    def _diagnostics(self, key, op):
        path_value = op.get("path")
        if not isinstance(path_value, str) or not path_value:
            return {
                "key": key,
                "status": "error",
                "reason": "diagnostics needs a path",
            }
        path = self._resolve(path_value)
        if not path.is_file():
            return {"key": key, "status": "missing", "path": path_value}
        for subscriber in self._subscribers:
            diagnostics = subscriber.diagnostics(path)
            if diagnostics is not None:
                return {
                    "key": key,
                    "status": "ok",
                    "path": path_value,
                    "diagnostics": diagnostics,
                }
        return {"key": key, "status": "unsupported", "path": path_value}

    def _read(self, key, op):
        path_value = op.get("path")
        if not path_value:
            return {
                "key": key,
                "status": "error",
                "reason": "read needs a path",
            }
        path = self._resolve(path_value)
        if not path.is_file():
            return {"key": key, "status": "missing", "path": path_value}
        data = path.read_bytes()
        if len(data) > MAX_READ_BYTES:
            return {
                "key": key,
                "status": "too_large",
                "path": path_value,
                "bytes": len(data),
                "hint": "read a region through the shell instead",
            }
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            return {
                "key": key,
                "status": "binary",
                "path": path_value,
                "bytes": len(data),
            }
        served = self._served.get(str(path))
        if served == content:
            return {"key": key, "status": "unchanged", "path": path_value}
        self._served[str(path)] = content
        if served is None:
            return {
                "key": key,
                "status": "ok",
                "path": path_value,
                "content": content,
            }
        diff = difflib.unified_diff(
            served.splitlines(keepends=True),
            content.splitlines(keepends=True),
            fromfile=f"{path_value}:as-you-last-saw-it",
            tofile=path_value,
        )
        return {
            "key": key,
            "status": "changed",
            "path": path_value,
            "diff": "".join(diff),
        }

    def _shell(self, key, op):
        command = op.get("command")
        if not isinstance(command, str):
            return {
                "key": key,
                "status": "error",
                "reason": "shell needs a string command",
            }
        try:
            completed = subprocess.run(
                ["zsh", "-c", command],
                cwd=self._root,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
                timeout=self._shell_timeout_seconds,
            )
        except subprocess.TimeoutExpired as expired:
            output = expired.stdout or ""
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            output, truncated = self._bounded_output(output)
            timeout = self._shell_timeout_seconds
            return {
                "key": key,
                "status": "timeout",
                "reason": f"command exceeded {timeout} seconds",
                "output": output,
                "truncated": truncated,
            }
        output, truncated = self._bounded_output(completed.stdout)
        status = "ok" if completed.returncode == 0 else "failed"
        return {
            "key": key,
            "status": status,
            "exit_code": completed.returncode,
            "output": output,
            "truncated": truncated,
        }

    def _bounded_output(self, output):
        limit = self._max_shell_output_bytes
        encoded = output.encode("utf-8")
        if len(encoded) <= limit:
            return output, False
        # The prefix of valid UTF-8 stays valid except possibly at the
        # cut point, so dropping an incomplete final character is safe.
        clipped = encoded[:limit].decode("utf-8", errors="ignore")
        return f"{clipped}\n[output truncated at {limit} bytes]", True

    def _patch(self, key, op, changes):
        document = op.get("document")
        if not isinstance(document, str):
            return {
                "key": key,
                "status": "error",
                "reason": "patch needs a document",
            }
        try:
            sections = parse_document(document)
        except PatchError as error:
            return {"key": key, "status": "malformed", "reason": str(error)}
        records = []
        files = []
        for section in sections:
            try:
                result = self._apply_section(section, records, changes)
            except OSError as error:
                result = {
                    "path": section["path"],
                    "action": section["action"],
                    "status": "failed",
                    "reason": f"{type(error).__name__}: {error}",
                }
            files.append(result)
        undoable = bool(records) and self._undo_manager.remember(key, records)
        applied = sum(1 for file in files if file["status"] == "applied")
        if applied == len(files):
            status = "applied"
        elif applied:
            status = "partial"
        else:
            status = "failed"
        result = {
            "key": key,
            "status": status,
            "files": files,
            "undoable": undoable,
        }
        diff = "".join(file.get("diff", "") for file in files)
        if diff:
            result["diff"] = diff
        return result

    def _apply_section(self, section, records, changes):
        action = section["action"]
        path_value = section["path"]
        path = self._resolve(path_value)
        result = {"path": path_value, "action": action}
        if action == "add":
            if path.exists():
                return {
                    **result,
                    "status": "failed",
                    "reason": "file already exists",
                }
            self._write(
                path,
                section["content"],
                records,
                changes,
                before=None,
                kind="created",
            )
            diff = _unified_diff(
                None, section["content"], "/dev/null", path_value
            )
            return {**result, "status": "applied", "diff": diff}
        before = self._read_text(path)
        if before is None:
            return {
                **result,
                "status": "failed",
                "reason": "file is missing or not utf-8 text",
            }
        if action == "delete":
            path.unlink()
            records.append((path, before, None))
            self._served.pop(str(path), None)
            changes.append({"path": str(path), "kind": "deleted"})
            diff = _unified_diff(before, None, path_value, "/dev/null")
            return {**result, "status": "applied", "diff": diff}
        try:
            after = apply_update(before, section["hunks"])
        except PatchError as error:
            return {**result, "status": "failed", "reason": str(error)}
        move_to = section["move_to"]
        if move_to is None:
            self._write(
                path, after, records, changes, before=before, kind="modified"
            )
            diff = _unified_diff(before, after, path_value, path_value)
            return {**result, "status": "applied", "diff": diff}
        target = self._resolve(move_to)
        if target.exists():
            return {
                **result,
                "status": "failed",
                "reason": "move destination exists",
            }
        self._write(
            target, after, records, changes, before=None, kind="created"
        )
        try:
            path.unlink()
        except OSError:
            target.unlink(missing_ok=True)
            records.pop()
            changes.pop()
            self._served.pop(str(target), None)
            raise
        records.append((path, before, None))
        self._served.pop(str(path), None)
        changes.append({
            "path": str(path),
            "kind": "moved",
            "moved_to": str(target),
        })
        diff = _unified_diff(before, after, path_value, move_to)
        return {
            **result,
            "status": "applied",
            "moved_to": move_to,
            "diff": diff,
        }

    def _undo(self, key, op, changes):
        of = op.get("of")
        try:
            reverted_changes = self._undo_manager.undo(of)
        except UndoUnavailable as error:
            return {"key": key, "status": "error", "reason": str(error)}
        except UndoConflict as error:
            return {"key": key, "status": "conflict", "reason": str(error)}
        files = []
        for change in reverted_changes:
            path = Path(change["path"])
            if change["kind"] == "deleted":
                self._served.pop(change["path"], None)
            else:
                self._served[change["path"]] = self._read_text(path)
            changes.append({"path": change["path"], "kind": change["kind"]})
            path_value = self._display_path(path)
            fromfile = "/dev/null" if change["before"] is None else path_value
            tofile = "/dev/null" if change["after"] is None else path_value
            diff = _unified_diff(
                change["before"], change["after"], fromfile, tofile
            )
            files.append({
                "path": path_value,
                "status": "reverted",
                "diff": diff,
            })
        return {
            "key": key,
            "status": "reverted",
            "files": files,
            "diff": "".join(file["diff"] for file in files),
        }

    def _write(self, path, content, records, changes, *, before, kind):
        self._write_bytes(path, content)
        records.append((path, before, content))
        changes.append({"path": str(path), "kind": kind})

    def _write_bytes(self, path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
        self._served[str(path)] = content

    def _read_text(self, path):
        if not path.is_file():
            return None
        try:
            return path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            return None

    def _resolve(self, value):
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = self._root / path
        # Resolving gives every spelling of a file one ledger identity and
        # matches the resolved paths language modes report diagnostics for.
        return path.resolve()

    def _display_path(self, path):
        try:
            return str(path.relative_to(self._root))
        except ValueError:
            return str(path)


class ToolClient:
    def __init__(self, server):
        self._server = server
        self._next_id = 0
        self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "clive", "version": version("clive")},
            },
        )
        self._tools = self._request("tools/list", {})["tools"]

    def responses_tools(self):
        return [
            {
                "type": "function",
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["inputSchema"],
                "strict": False,
            }
            for tool in self._tools
        ]

    def call(self, name, arguments_text):
        try:
            arguments = json.loads(arguments_text)
        except ValueError as error:
            return json.dumps({
                "error": f"arguments are not valid JSON: {error}"
            })
        result = self._request(
            "tools/call", {"name": name, "arguments": arguments}
        )
        parts = [
            content["text"]
            for content in result["content"]
            if content["type"] == "text"
        ]
        return "\n".join(parts)

    def _request(self, method, params):
        self._next_id += 1
        request = {
            "jsonrpc": "2.0",
            "id": self._next_id,
            "method": method,
            "params": params,
        }
        # The JSON round trips guarantee the in-process transport cannot
        # pass values a stdio transport could not carry.
        wire_request = json.loads(json.dumps(request))
        response = json.loads(
            json.dumps(self._server.handle_request(wire_request))
        )
        if "error" in response:
            message = response["error"]["message"]
            error_message = f"tool server error: {message}"
            raise RuntimeError(error_message)
        return response["result"]


def _tool_text(text, *, is_error=False):
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _argument_error(message):
    return _tool_text(json.dumps({"error": message}), is_error=True)


def _unified_diff(before, after, fromfile, tofile):
    before_lines = [] if before is None else before.splitlines(keepends=True)
    after_lines = [] if after is None else after.splitlines(keepends=True)
    lines = difflib.unified_diff(
        before_lines, after_lines, fromfile=fromfile, tofile=tofile
    )
    normalized = []
    for line in lines:
        if line.endswith("\n"):
            normalized.append(line)
            continue
        normalized.extend((f"{line}\n", "\\ No newline at end of file\n"))
    if not normalized and fromfile != tofile:
        return f"--- {fromfile}\n+++ {tofile}\n"
    return "".join(normalized)
