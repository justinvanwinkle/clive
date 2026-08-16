"""Python file mode backed by ty's language server."""

import json
import subprocess
from pathlib import Path
from urllib.parse import unquote
from urllib.parse import urlparse

from clive.tools import ModeError


class LspError(ModeError):
    pass


class TyLanguageServer:
    def __init__(self, root, command):
        self._root = Path(root).resolve()
        self._command = command
        self._process = None
        self._next_id = 0
        self._versions = {}
        self._push_diagnostics = {}

    def __enter__(self):
        return self

    def __exit__(self, error_type, error, traceback):
        self.close()

    def close(self):
        process = self._process
        if process is None:
            return
        try:
            self._request("shutdown", None)
            self._notify("exit", None)
        except BrokenPipeError, EOFError, LspError:
            pass
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait()
            self._process = None

    def synchronize(self, changes):
        diagnostics = {}
        for change in changes:
            path = Path(change["path"]).resolve()
            moved_to = change.get("moved_to")
            if change["kind"] in {"deleted", "moved"}:
                self._close(path)
            if moved_to is not None:
                target = Path(moved_to).resolve()
                if _is_python(target) and target.is_file():
                    self._open_or_change(target)
                    diagnostics[str(target)] = self.diagnostics(target)
            elif _is_python(path) and path.is_file():
                self._open_or_change(path)
                diagnostics[str(path)] = self.diagnostics(path)
        return diagnostics

    def diagnostics(self, path):
        path = Path(path).resolve()
        self._start()
        self._open_or_change(path)
        uri = path.as_uri()
        result = self._request(
            "textDocument/diagnostic", {"textDocument": {"uri": uri}}
        )
        if isinstance(result, dict) and isinstance(result.get("items"), list):
            return [
                _normalize_diagnostic(path, item) for item in result["items"]
            ]
        return self._push_diagnostics.get(uri, [])

    def _start(self):
        if self._process is not None:
            return
        try:
            self._process = subprocess.Popen(
                self._command,
                cwd=self._root,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError as error:
            message = f"cannot start ty language server: {error}"
            raise LspError(message) from error
        root_uri = self._root.as_uri()
        self._request(
            "initialize",
            {
                "processId": None,
                "rootUri": root_uri,
                "workspaceFolders": [
                    {"name": self._root.name, "uri": root_uri}
                ],
                "capabilities": {
                    "workspace": {"configuration": True},
                    "textDocument": {
                        "synchronization": {"didOpen": True, "didChange": True},
                        "diagnostic": {"dynamicRegistration": True},
                    },
                },
            },
        )
        self._notify("initialized", {})

    def _open_or_change(self, path):
        self._start()
        text = path.read_text(encoding="utf-8")
        uri = path.as_uri()
        version = self._versions.get(path)
        if version is None:
            self._versions[path] = 0
            self._notify(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": uri,
                        "languageId": "python",
                        "version": 0,
                        "text": text,
                    }
                },
            )
            return
        version += 1
        self._versions[path] = version
        self._notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": version},
                "contentChanges": [{"text": text}],
            },
        )

    def _close(self, path):
        if path not in self._versions:
            return
        self._notify(
            "textDocument/didClose", {"textDocument": {"uri": path.as_uri()}}
        )
        del self._versions[path]

    def _notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method, params):
        self._next_id += 1
        request_id = self._next_id
        self._send({
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        })
        while True:
            message = self._receive()
            if message.get("id") == request_id:
                if "error" in message:
                    raise LspError(str(message["error"]))
                return message.get("result")
            self._handle_server_message(message)

    def _handle_server_message(self, message):
        method = message.get("method")
        if method == "textDocument/publishDiagnostics":
            params = message["params"]
            path = _uri_path(params["uri"])
            self._push_diagnostics[params["uri"]] = [
                _normalize_diagnostic(path, item)
                for item in params.get("diagnostics", [])
            ]
        if "id" in message:
            result = [] if method == "workspace/configuration" else None
            self._send({
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": result,
            })

    def _send(self, message):
        process = self._process
        if process is None or process.stdin is None:
            message = "ty language server is not running"
            raise LspError(message)
        body = json.dumps(message, separators=(",", ":")).encode()
        process.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode())
        process.stdin.write(body)
        process.stdin.flush()

    def _receive(self):
        process = self._process
        if process is None or process.stdout is None:
            message = "ty language server is not running"
            raise LspError(message)
        headers = {}
        while True:
            line = process.stdout.readline()
            if not line:
                message = "ty language server stopped"
                raise EOFError(message)
            if line == b"\r\n":
                break
            name, _, value = line.decode("ascii").partition(":")
            headers[name.lower()] = value.strip()
        length = int(headers["content-length"])
        return json.loads(process.stdout.read(length))


class PythonMode:
    def __init__(self, root, command):
        self._server = TyLanguageServer(root, command)

    def notify_changes(self, event):
        python_changes = [
            change
            for change in event["changes"]
            if _is_python(Path(change.get("moved_to", change["path"])))
            or _is_python(Path(change["path"]))
        ]
        if not python_changes:
            return {}
        return self._server.synchronize(python_changes)

    def __enter__(self):
        return self

    def __exit__(self, error_type, error, traceback):
        self.close()

    def diagnostics(self, path):
        path = Path(path)
        if not _is_python(path):
            return None
        return self._server.diagnostics(path)

    def close(self):
        self._server.close()


def _is_python(path):
    return path.suffix.lower() in {".py", ".pyi"}


def _uri_path(uri):
    return Path(unquote(urlparse(uri).path))


def _normalize_diagnostic(path, item):
    return {
        "path": str(path),
        "range": item.get("range"),
        "severity": item.get("severity"),
        "code": item.get("code"),
        "message": item.get("message", ""),
        "related_information": item.get("relatedInformation", []),
    }
