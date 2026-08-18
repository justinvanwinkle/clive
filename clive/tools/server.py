"""MCP protocol dispatch and its in-process client."""

import json
import logging
import time
from importlib.metadata import version
from pathlib import Path

from clive.editing.undo import UndoManager
from clive.mode_router import ModeError
from clive.mode_router import ModeRouter
from clive.modes.base_text import BaseTextMode
from clive.tools.shell import DEFAULT_MAX_SHELL_OUTPUT_BYTES
from clive.tools.shell import ShellExecutor

log = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-06-18"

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
                        ],
                    },
                    "path": {"type": "string"},
                    "document": {"type": "string"},
                    "of": {"type": "string"},
                },
                "required": ["key", "op"],
            },
        }
    },
    "required": ["ops"],
}

RUN_DESCRIPTION = (
    "Run a non-interactive command directly in the workspace. Pass a "
    "non-empty string argument list. Use ['zsh', '-c', SCRIPT] only when "
    "shell syntax is required. Standard output and standard error are merged "
    "in emitted order. The command has a time limit and long output is "
    "truncated with a visible marker."
)

RUN_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "command": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
        }
    },
    "required": ["command"],
    "additionalProperties": False,
}

READ_SCREEN_DESCRIPTION = (
    "Read text and styling from the visible terminal screen. With no bounds, "
    "returns all visible cells. A bounded region uses terminal-cell "
    "coordinates whose fixed origin (x=0, y=0) is the bottom-left cell; "
    "x increases right and y increases up. Pass the lower-left x and y "
    "plus positive width and height. Returned lines are ordered visually "
    "from the region's top edge down to its bottom edge. Non-default ANSI "
    "styling is returned as positioned style_runs containing their exact "
    "text, foreground and background colors, and active attributes. The "
    "capture "
    "mirrors terminal output written since Clive started."
)

READ_SCREEN_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "x": {
            "type": "integer",
            "minimum": 0,
            "description": "column of the lower-left cell; increases right",
        },
        "y": {
            "type": "integer",
            "minimum": 0,
            "description": "row of the lower-left cell; increases upward",
        },
        "width": {
            "type": "integer",
            "minimum": 1,
            "description": "number of terminal columns to capture",
        },
        "height": {
            "type": "integer",
            "minimum": 1,
            "description": "number of terminal rows to capture",
        },
    },
    "additionalProperties": False,
}

TTY_INFO_DESCRIPTION = (
    "Report everything Clive can determine about the current TTY: device "
    "descriptors, dimensions, encoding, process groups, terminal-related "
    "environment, termios settings, and screen-capture scope."
)

TTY_INFO_INPUT_SCHEMA = {"type": "object", "properties": {}}


class BuiltinToolServer:
    def __init__(
        self,
        root,
        undo_manager: UndoManager,
        output_directory,
        *,
        shell_timeout_seconds,
        max_shell_output_bytes=DEFAULT_MAX_SHELL_OUTPUT_BYTES,
        terminal_screen=None,
    ):
        root = Path(root)
        base_text = BaseTextMode(root, undo_manager)
        self._shell = ShellExecutor(
            root,
            output_directory,
            timeout_seconds=shell_timeout_seconds,
            max_output_bytes=max_shell_output_bytes,
        )
        self._used_keys = set(undo_manager.keys())
        self._mode_router = ModeRouter(base_text)
        self._terminal_screen = terminal_screen

    def subscribe(self, mode):
        self._mode_router.register(mode)

    def handle_request(self, request, cancel=None):
        response = {"jsonrpc": "2.0", "id": request.get("id")}
        method = request["method"]
        log.debug(
            "tool server request id=%s method=%s", request.get("id"), method
        )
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
                    },
                    {
                        "name": "run",
                        "description": RUN_DESCRIPTION,
                        "inputSchema": RUN_INPUT_SCHEMA,
                    },
                    {
                        "name": "read_screen",
                        "description": READ_SCREEN_DESCRIPTION,
                        "inputSchema": READ_SCREEN_INPUT_SCHEMA,
                    },
                    {
                        "name": "tty_info",
                        "description": TTY_INFO_DESCRIPTION,
                        "inputSchema": TTY_INFO_INPUT_SCHEMA,
                    },
                ]
            }
        elif method == "tools/call":
            response["result"] = self._call_tool(request["params"], cancel)
        else:
            response["error"] = {
                "code": -32601,
                "message": f"unknown method {method!r}",
            }
        return response

    def _call_tool(self, params, cancel):
        name = params["name"]
        log.info("tool dispatch starting name=%s", name)
        if name in {"read_screen", "tty_info"}:
            return self._call_terminal_tool(name, params.get("arguments"))
        if name == "run":
            arguments = params.get("arguments")
            if not isinstance(arguments, dict):
                return _argument_error("arguments must be an object")
            result = self._shell.execute(
                "run", arguments.get("command"), cancel
            )
            return _tool_text(json.dumps(result))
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
        results = []
        log.info("fs batch starting operations=%d", len(ops))
        for op in ops:
            results.append(self._execute(op, changes, cancel))
            if cancel is not None and cancel.is_cancelled:
                break
        if changes:
            self._add_diagnostics(results, changes)
        payload = {"execution": "sequential", "results": results}
        log.info(
            "fs batch completed operations=%d changes=%d cancelled=%s",
            len(results),
            len(changes),
            cancel is not None and cancel.is_cancelled,
        )
        return _tool_text(json.dumps(payload))

    def _call_terminal_tool(self, name, arguments):
        if self._terminal_screen is None:
            return _argument_error("terminal capture is unavailable")
        if not isinstance(arguments, dict):
            return _argument_error("arguments must be an object")
        if name == "tty_info":
            if arguments:
                return _argument_error("tty_info does not accept arguments")
            payload = self._terminal_screen.info()
        else:
            payload = self._terminal_screen.read(arguments)
        return _tool_text(json.dumps(payload))

    def _execute(self, op, changes, cancel):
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
        log.debug("fs operation starting key=%s action=%s", key, op.get("op"))
        try:
            result = self._dispatch(key, op, changes, cancel)
        except (OSError, ValueError, ModeError) as error:
            log.exception(
                "fs operation failed key=%s action=%s", key, op.get("op")
            )
            return {
                "key": key,
                "status": "error",
                "reason": f"{type(error).__name__}: {error}",
            }
        log.debug(
            "fs operation completed key=%s action=%s status=%s",
            key,
            op.get("op"),
            result.get("status"),
        )
        return result

    def _dispatch(self, key, op, changes, cancel):
        action = op.get("op")
        if action == "read":
            return self._mode_router.read(key, op.get("path"))
        if action == "patch":
            return self._mode_router.patch(key, op.get("document"), changes)
        if action == "undo":
            return self._mode_router.undo(key, op.get("of"), changes)
        if action == "diagnostics":
            return self._diagnostics(key, op.get("path"))
        return {
            "key": key,
            "status": "error",
            "reason": f"unknown op {action!r}",
        }

    def _add_diagnostics(self, results, changes):
        try:
            diagnostics = self._mode_router.notify_changes({"changes": changes})
        except ModeError as error:
            for result in results:
                if "files" in result:
                    result["diagnostics_error"] = str(error)
            return
        for result in results:
            files = result.get("files", [])
            relevant = {
                path: items
                for path, items in diagnostics.items()
                if any(
                    str(self._mode_router.resolve(file["path"])) == path
                    for file in files
                )
            }
            if relevant:
                result["diagnostics"] = relevant

    def _diagnostics(self, key, path_value):
        if not isinstance(path_value, str) or not path_value:
            return {
                "key": key,
                "status": "error",
                "reason": "diagnostics needs a path",
            }
        path = self._mode_router.resolve(path_value)
        if not path.is_file():
            return {"key": key, "status": "missing", "path": path_value}
        diagnostics = self._mode_router.diagnostics(path)
        if diagnostics is None:
            return {"key": key, "status": "unsupported", "path": path_value}
        return {
            "key": key,
            "status": "ok",
            "path": path_value,
            "diagnostics": diagnostics,
        }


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

    def call(self, name, arguments_text, cancel=None):
        started = time.monotonic()
        log.info(
            "tool invocation received name=%s argument_bytes=%d",
            name,
            len(arguments_text.encode("utf-8")),
        )
        try:
            arguments = json.loads(arguments_text)
        except ValueError as error:
            log.warning("tool arguments invalid name=%s: %s", name, error)
            return json.dumps({
                "error": f"arguments are not valid JSON: {error}"
            })
        result = self._request(
            "tools/call", {"name": name, "arguments": arguments}, cancel
        )
        parts = [
            content["text"]
            for content in result["content"]
            if content["type"] == "text"
        ]
        output = "\n".join(parts)
        log.info(
            "tool invocation finished name=%s output_bytes=%d elapsed_ms=%d",
            name,
            len(output.encode("utf-8")),
            int((time.monotonic() - started) * 1000),
        )
        return output

    def _request(self, method, params, cancel=None):
        self._next_id += 1
        request_id = self._next_id
        started = time.monotonic()
        log.debug("tool client request id=%d method=%s", request_id, method)
        request = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }
        wire_request = json.loads(json.dumps(request))
        response = json.loads(
            json.dumps(self._server.handle_request(wire_request, cancel))
        )
        if "error" in response:
            message = response["error"]["message"]
            log.error(
                "tool client request failed id=%d method=%s: %s",
                request_id,
                method,
                message,
            )
            error_message = f"tool server error: {message}"
            raise RuntimeError(error_message)
        log.debug(
            "tool client request finished id=%d method=%s elapsed_ms=%d",
            request_id,
            method,
            int((time.monotonic() - started) * 1000),
        )
        return response["result"]


def _tool_text(text, *, is_error=False):
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _argument_error(message):
    return _tool_text(json.dumps({"error": message}), is_error=True)
