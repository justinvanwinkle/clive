"""Shared Language Server Protocol transport for built-in file modes."""

import json
import logging
import queue
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import unquote
from urllib.parse import urlparse

from clive.mode_router import ModeError

log = logging.getLogger(__name__)

SHUTDOWN_TIMEOUT_SECONDS = 5
_SERVER_STOPPED = object()


class LspError(ModeError):
    pass


class LspLanguageServer:
    def __init__(
        self,
        root,
        command,
        language_ids,
        diagnostics_kind,
        server_name,
        initialization_options=None,
        *,
        request_timeout_seconds,
        wait_for_quiescence=False,
    ):
        self._root = Path(root).resolve()
        self._command = command
        self._language_ids = dict(language_ids)
        self._diagnostics_kind = diagnostics_kind
        self._server_name = server_name
        self._initialization_options = initialization_options
        self._active_initialization_options = None
        self._request_timeout_seconds = request_timeout_seconds
        self._wait_for_quiescence = wait_for_quiescence
        self._process = None
        self._messages = None
        self._next_id = 0
        self._versions = {}
        self._push_diagnostics = {}

    def close(self):
        if self._process is None:
            return
        shutdown_timeout = min(
            SHUTDOWN_TIMEOUT_SECONDS, self._request_timeout_seconds
        )
        log.info(
            "language server stopping name=%s pid=%d",
            self._server_name,
            self._process.pid,
        )
        try:
            self._request("shutdown", None, timeout=shutdown_timeout)
            self._notify("exit", None)
        except LspError:
            pass
        finally:
            self._abandon_process()
            log.info("language server stopped name=%s", self._server_name)

    def supports(self, path):
        return Path(path).suffix.lower() in self._language_ids

    def synchronize(self, changes):
        log.debug(
            "language server synchronizing name=%s changes=%d",
            self._server_name,
            len(changes),
        )
        diagnostics = {}
        for change in changes:
            path = Path(change["path"]).resolve()
            moved_to = change.get("moved_to")
            if change["kind"] in {"deleted", "moved"}:
                self._close(path)
            if moved_to is not None:
                target = Path(moved_to).resolve()
                if self.supports(target) and target.is_file():
                    diagnostics[str(target)] = self.diagnostics(target)
            elif self.supports(path) and path.is_file():
                diagnostics[str(path)] = self.diagnostics(path)
        return diagnostics

    def diagnostics(self, path):
        started = time.monotonic()
        log.debug(
            "language diagnostics starting name=%s path=%s",
            self._server_name,
            path,
        )
        path = Path(path).resolve()
        self._open_or_change(path)
        uri = path.as_uri()
        diagnostics_kind = self._diagnostics_kind
        if callable(diagnostics_kind):
            diagnostics_kind = diagnostics_kind(path)
        if diagnostics_kind == "push":
            result = self._wait_for_push(uri)
            log.debug(
                "language diagnostics finished name=%s path=%s count=%d "
                "elapsed_ms=%d",
                self._server_name,
                path,
                len(result),
                int((time.monotonic() - started) * 1000),
            )
            return result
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

    def _start(self, path):
        if self._process is not None:
            return
        initialization_options = self._initialization_options
        if callable(initialization_options):
            initialization_options = initialization_options(path)
        self._active_initialization_options = initialization_options
        command = self._command() if callable(self._command) else self._command
        log.info(
            "language server starting name=%s root=%s",
            self._server_name,
            self._root,
        )
        try:
            self._process = subprocess.Popen(
                command,
                cwd=self._root,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError as error:
            message = (
                f"cannot start {self._server_name} language server: {error}"
            )
            raise LspError(message) from error
        self._messages = queue.Queue()
        reader = threading.Thread(
            target=_read_messages,
            args=(self._process.stdout, self._messages),
            name=f"{self._server_name}-lsp-reader",
            daemon=True,
        )
        reader.start()
        log.info(
            "language server process started name=%s pid=%d",
            self._server_name,
            self._process.pid,
        )
        root_uri = self._root.as_uri()
        parameters = {
            "processId": None,
            "rootUri": root_uri,
            "workspaceFolders": [{"name": self._root.name, "uri": root_uri}],
            "capabilities": {
                "workspace": {"configuration": True},
                "textDocument": {
                    "synchronization": {"didOpen": True, "didChange": True},
                    "diagnostic": {"dynamicRegistration": True},
                    "publishDiagnostics": {"versionSupport": False},
                },
            },
        }
        if self._wait_for_quiescence:
            parameters["capabilities"]["experimental"] = {
                "serverStatusNotification": True
            }
        if initialization_options is not None:
            parameters["initializationOptions"] = initialization_options
        self._request("initialize", parameters)
        self._notify("initialized", {})
        if initialization_options is not None:
            self._notify(
                "workspace/didChangeConfiguration",
                {"settings": initialization_options},
            )
        if self._wait_for_quiescence:
            self._wait_until_quiescent()
        log.info("language server initialized name=%s", self._server_name)

    def _open_or_change(self, path):
        initialization_options = self._initialization_options
        if callable(initialization_options):
            initialization_options = initialization_options(path)
        if (
            self._process is not None
            and initialization_options != self._active_initialization_options
        ):
            self.close()
        self._start(path)
        text = path.read_text()
        uri = path.as_uri()
        self._push_diagnostics.pop(uri, None)
        version = self._versions.get(uri)
        if version is None:
            self._versions[uri] = 0
            self._notify(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": uri,
                        "languageId": self._language_ids[path.suffix.lower()],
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
        self._push_diagnostics.pop(uri, None)

    def _wait_for_push(self, uri):
        deadline = time.monotonic() + self._request_timeout_seconds
        while uri not in self._push_diagnostics:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._abandon_process()
                message = (
                    f"{self._server_name} language server did not publish "
                    "diagnostics within "
                    f"{self._request_timeout_seconds} seconds"
                )
                raise LspError(message)
            self._handle_server_message(self._receive(remaining))
        return self._push_diagnostics[uri]

    def _wait_until_quiescent(self):
        deadline = time.monotonic() + self._request_timeout_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._abandon_process()
                message = (
                    f"{self._server_name} language server did not become "
                    f"ready within {self._request_timeout_seconds} seconds"
                )
                raise LspError(message)
            message = self._receive(remaining)
            self._handle_server_message(message)
            if message.get("method") != "experimental/serverStatus":
                continue
            if message.get("params", {}).get("quiescent"):
                return

    def _notify(self, method, params):
        log.debug(
            "LSP notification name=%s method=%s", self._server_name, method
        )
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method, params, timeout=None):
        started = time.monotonic()
        if timeout is None:
            timeout = self._request_timeout_seconds
        self._next_id += 1
        request_id = self._next_id
        log.debug(
            "LSP request starting name=%s id=%d method=%s timeout=%s",
            self._server_name,
            request_id,
            method,
            timeout,
        )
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
                log.debug(
                    "LSP request finished name=%s id=%d method=%s "
                    "elapsed_ms=%d",
                    self._server_name,
                    request_id,
                    method,
                    int((time.monotonic() - started) * 1000),
                )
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
                "result": _server_request_result(
                    message, self._active_initialization_options
                ),
            })

    def _send(self, payload):
        process = self._process
        if process is None or process.stdin is None:
            message = f"{self._server_name} language server is not running"
            raise LspError(message)
        body = json.dumps(payload, separators=(",", ":")).encode()
        header = f"Content-Length: {len(body)}\r\n\r\n".encode()
        try:
            process.stdin.write(header)
            process.stdin.write(body)
            process.stdin.flush()
        except (OSError, ValueError) as error:
            self._abandon_process()
            message = (
                f"cannot write to {self._server_name} language server: {error}"
            )
            raise LspError(message) from error

    def _receive(self, timeout):
        messages = self._messages
        if messages is None:
            message = f"{self._server_name} language server is not running"
            raise LspError(message)
        try:
            received = messages.get(timeout=timeout)
        except queue.Empty:
            self._abandon_process()
            message = (
                f"{self._server_name} language server did not respond within "
                f"{timeout} seconds"
            )
            raise LspError(message) from None
        if received is _SERVER_STOPPED:
            self._abandon_process()
            message = f"{self._server_name} language server stopped"
            raise LspError(message)
        return received

    def _abandon_process(self):
        process = self._process
        if process is None:
            return
        self._process = None
        self._messages = None
        self._active_initialization_options = None
        self._versions.clear()
        self._push_diagnostics.clear()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=SHUTDOWN_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        else:
            process.wait()


class LspMode:
    def __init__(
        self,
        root,
        command,
        language_ids,
        diagnostics_kind,
        server_name,
        initialization_options=None,
        *,
        request_timeout_seconds,
        wait_for_quiescence=False,
    ):
        self._server = LspLanguageServer(
            root,
            command,
            language_ids,
            diagnostics_kind,
            server_name,
            initialization_options,
            request_timeout_seconds=request_timeout_seconds,
            wait_for_quiescence=wait_for_quiescence,
        )
        self._servers = [self._server]

    def add_server(
        self,
        root,
        command,
        language_ids,
        diagnostics_kind,
        server_name,
        initialization_options=None,
        *,
        request_timeout_seconds,
        wait_for_quiescence=False,
    ):
        server = LspLanguageServer(
            root,
            command,
            language_ids,
            diagnostics_kind,
            server_name,
            initialization_options,
            request_timeout_seconds=request_timeout_seconds,
            wait_for_quiescence=wait_for_quiescence,
        )
        self._servers.append(server)

    def notify_changes(self, event):
        changes = [
            change
            for change in event["changes"]
            if any(
                server.supports(
                    Path(change.get("moved_to", change["path"]))
                )
                or server.supports(Path(change["path"]))
                for server in self._servers
            )
        ]
        if not changes:
            return {}
        diagnostics = {}
        errors = []
        for server in self._servers:
            try:
                server_diagnostics = server.synchronize(changes)
            except LspError as error:
                errors.append(error)
                continue
            for path, items in server_diagnostics.items():
                diagnostics.setdefault(path, []).extend(items)
        _raise_lsp_errors(errors)
        return diagnostics

    def __enter__(self):
        return self

    def __exit__(self, error_type, error, traceback):
        self.close()

    def diagnostics(self, path):
        path = Path(path)
        servers = [
            server for server in self._servers if server.supports(path)
        ]
        if not servers:
            return None
        diagnostics = []
        errors = []
        for server in servers:
            try:
                diagnostics.extend(server.diagnostics(path))
            except LspError as error:
                errors.append(error)
        _raise_lsp_errors(errors)
        return diagnostics

    def close(self):
        for server in self._servers:
            server.close()


def _raise_lsp_errors(errors):
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise LspError("; ".join(str(error) for error in errors))


def _read_messages(stdout, messages):
    try:
        while True:
            message = _read_framed_message(stdout)
            if message is None:
                return
            messages.put(message)
    finally:
        messages.put(_SERVER_STOPPED)


def _read_framed_message(stdout):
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


def _server_request_result(message, settings):
    if message.get("method") != "workspace/configuration":
        return None
    items = message.get("params", {}).get("items", [])
    return [
        _configuration_value(settings, item.get("section")) for item in items
    ]


def _configuration_value(settings, section):
    value = settings
    if not section:
        return value
    for key in section.split("."):
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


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
