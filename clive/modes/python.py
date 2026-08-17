"""Python file mode backed by ty's language server."""

import json
import queue
import subprocess
import threading
from pathlib import Path
from urllib.parse import unquote
from urllib.parse import urlparse

from clive.mode_router import ModeError

DEFAULT_REQUEST_TIMEOUT_SECONDS = 60
_SHUTDOWN_TIMEOUT_SECONDS = 5
# Queued by the reader thread when the server's stdout closes.
_SERVER_STOPPED = object()


class LspError(ModeError):
    pass


class TyLanguageServer:
    def __init__(self, root, command, *, request_timeout_seconds):
        self._root = Path(root).resolve()
        self._command = command
        self._request_timeout_seconds = request_timeout_seconds
        self._process = None
        self._messages = None
        self._next_id = 0
        self._versions = {}
        self._push_diagnostics = {}

    def __enter__(self):
        return self

    def __exit__(self, error_type, error, traceback):
        self.close()

    def close(self):
        if self._process is None:
            return
        shutdown_timeout = min(
            _SHUTDOWN_TIMEOUT_SECONDS, self._request_timeout_seconds
        )
        try:
            self._request("shutdown", None, timeout=shutdown_timeout)
            self._notify("exit", None)
        except LspError:
            pass
        finally:
            self._abandon_process()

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
                _normalize_diagnostic(
                    _display_diagnostic_path(self._root, path), item
                )
                for item in result["items"]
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
        self._messages = queue.Queue()
        reader = threading.Thread(
            target=_read_messages,
            args=(self._process.stdout, self._messages),
            name="ty-lsp-reader",
            daemon=True,
        )
        reader.start()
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
        version = self._versions.get(uri)
        if version is None:
            self._versions[uri] = 0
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
        self._versions[uri] = version
        self._notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": version},
                "contentChanges": [{"text": text}],
            },
        )

    def _close(self, path):
        uri = path.as_uri()
        if uri not in self._versions:
            return
        self._notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        del self._versions[uri]

    def _notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method, params, timeout=None):
        if timeout is None:
            timeout = self._request_timeout_seconds
        self._next_id += 1
        request_id = self._next_id
        self._send({
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        })
        while True:
            message = self._receive(timeout)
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
                _normalize_diagnostic(
                    _display_diagnostic_path(self._root, path), item
                )
                for item in params.get("diagnostics", [])
            ]
        if "id" in message:
            self._send({
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": _server_request_result(message),
            })

    def _send(self, payload):
        process = self._process
        if process is None or process.stdin is None:
            message = "ty language server is not running"
            raise LspError(message)
        body = json.dumps(payload, separators=(",", ":")).encode()
        header = f"Content-Length: {len(body)}\r\n\r\n".encode()
        try:
            process.stdin.write(header)
            process.stdin.write(body)
            process.stdin.flush()
        except (OSError, ValueError) as error:
            self._abandon_process()
            message = f"cannot write to ty language server: {error}"
            raise LspError(message) from error

    def _receive(self, timeout):
        messages = self._messages
        if messages is None:
            message = "ty language server is not running"
            raise LspError(message)
        try:
            received = messages.get(timeout=timeout)
        except queue.Empty:
            self._abandon_process()
            message = (
                f"ty language server did not respond within {timeout} seconds"
            )
            raise LspError(message) from None
        if received is _SERVER_STOPPED:
            self._abandon_process()
            message = "ty language server stopped"
            raise LspError(message)
        return received

    def _abandon_process(self):
        """Reap the server process and forget all per-server state.

        The document versions and pushed diagnostics describe the dead
        server's view; clearing them makes the next use start a fresh
        server and re-open files with didOpen.
        """
        process = self._process
        if process is None:
            return
        self._process = None
        self._messages = None
        self._versions.clear()
        self._push_diagnostics.clear()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=_SHUTDOWN_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        else:
            process.wait()


class PythonMode:
    def __init__(self, root, command, *, request_timeout_seconds):
        self._server = TyLanguageServer(
            root, command, request_timeout_seconds=request_timeout_seconds
        )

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


def _read_messages(stdout, messages):
    """Reader-thread loop: queue framed messages until the pipe closes."""
    try:
        while True:
            message = _read_framed_message(stdout)
            if message is None:
                return
            messages.put(message)
    finally:
        messages.put(_SERVER_STOPPED)


def _read_framed_message(stdout):
    """Read one Content-Length framed message, or None at end of stream.

    A malformed frame also returns None: the protocol offers no way to
    resynchronize mid-stream, so it is treated as the server stopping.
    """
    try:
        length = None
        while True:
            line = stdout.readline()
            if not line:
                return None
            if line == b"\r\n":
                break
            name, _, value = line.decode("ascii").partition(":")
            if name.lower() == "content-length":
                length = int(value.strip())
        if length is None:
            return None
        body = stdout.read(length)
        if len(body) < length:
            return None
        return json.loads(body)
    except OSError, ValueError, UnicodeDecodeError:
        return None


def _server_request_result(message):
    """Answer a server-to-client request with the shape it requires.

    A `workspace/configuration` result must hold one entry per requested
    item. ty panics and exits on a shorter array, which costs the whole
    server rather than one setting. Clive keeps no language-server
    settings, so every entry is null and ty applies its own defaults.
    """
    if message.get("method") != "workspace/configuration":
        return None
    items = message.get("params", {}).get("items", [])
    return [None] * len(items)


def _is_python(path):
    return path.suffix.lower() in {".py", ".pyi"}


def _uri_path(uri):
    return Path(unquote(urlparse(uri).path))


def _display_diagnostic_path(root, path):
    root = Path(root).resolve()
    path = Path(path).resolve()
    try:
        return str(path.relative_to(root))
    except ValueError:
        pass

    home = Path.home().resolve()
    try:
        return str(Path("~") / path.relative_to(home))
    except ValueError:
        pass

    if root == home:
        return str(path)
    try:
        return str(Path("..") / path.relative_to(root.parent))
    except ValueError:
        return str(path)


def _normalize_diagnostic(path, item):
    return {
        "path": str(path),
        "range": item.get("range"),
        "severity": item.get("severity"),
        "code": item.get("code"),
        "message": item.get("message", ""),
        "related_information": item.get("relatedInformation", []),
    }
