import json
import logging
import os
import queue
import signal
import subprocess
import threading
import time
from contextlib import suppress
from copy import deepcopy
from pathlib import Path
from typing import override
from urllib.parse import unquote
from urllib.parse import urlparse

from clive.constants import LSP_CAPABILITY_PROFILES
from clive.constants import LSP_CLIENT_CAPABILITIES
from clive.constants import LSP_TOOL_OPERATIONS
from clive.lsp_documents import DocumentSnapshot
from clive.lsp_documents import supports_capability
from clive.mode_router import ModeError
from clive.worker_thread import shutdown_step
from clive.worker_thread import StreamReaderThread
from clive.worker_thread import WorkerThread

log = logging.getLogger(__name__)

_SERVER_STOPPED = object()


class LspError(ModeError):
    pass


class LspSourceChanged(LspError):
    pass


class LspOperation:
    """One queued transaction and the process that only it may interrupt."""

    def __init__(self, action):
        self.action = action
        self.done = threading.Event()
        self.released = threading.Event()
        self._lock = threading.Lock()
        self._process = None
        self._messages = None
        self._error = None
        self._result = None
        self._finished = False

    def attach(self, process, messages):
        with self._lock:
            self._process = process
            self._messages = messages
            if self._error is not None:
                self._kill()

    def detach(self):
        with self._lock:
            self._process = None
            self._messages = None

    def interrupt(self):
        with self._lock:
            if self._finished:
                return
            self._error = LspError("language server operation interrupted")
            self._kill()
            self.done.set()

    def _kill(self):
        if self._process is not None and self._process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(self._process.pid, signal.SIGKILL)
        if self._messages is not None:
            self._messages.put(_SERVER_STOPPED)

    def complete(self, result=None, error=None):
        with self._lock:
            interrupted = self._error is not None
            self._finished = True
            self._process = None
            self._messages = None
            if not interrupted:
                self._result = result
                self._error = error
            self.done.set()
            self.released.set()
            return interrupted

    def result(self):
        self.check()
        with self._lock:
            return self._result

    def check(self):
        with self._lock:
            error = self._error
        if error is not None:
            raise error


class LspOwner(WorkerThread):
    """Serialize file synchronization and requests on one stdio connection."""

    def __init__(self, server, shutdown, timeout):
        super().__init__(
            f"{server._server_name}-lsp-owner",
            shutdown,
            shutdown_timeout_seconds=timeout,
        )
        self._server = server
        self._pending = queue.Queue()
        self._active_lock = threading.Lock()
        self._active = None

    def submit(self, operation):
        with self._active_lock:
            if self.is_stopping():
                operation.interrupt()
                return
            self._pending.put(operation)

    def work(self):
        while operation := self._pending.get(timeout=None):
            with self._active_lock:
                self._active = operation
                if self.is_stopping():
                    operation.interrupt()
            try:
                operation.check()
                self._server._operation = operation
                operation.attach(self._server._process, self._server._messages)
                result = operation.action()
                if operation.complete(result):
                    self._server._abandon_process()
            except LspSourceChanged as error:
                if operation.complete(error=error):
                    self._server._abandon_process()
            except Exception as error:
                try:
                    if self._server._operation is operation:
                        self._server._abandon_process()
                finally:
                    operation.complete(error=error)
            finally:
                self._server._operation = None
                with self._active_lock:
                    self._active = None
        self._server._abandon_process()

    def interrupt_work(self):
        with self._active_lock:
            if self._active is not None:
                self._active.interrupt()
            self._pending.put(None)


class LspReader(StreamReaderThread):
    def __init__(
        self, server_name, shutdown, stream, messages, shutdown_timeout_seconds
    ):
        super().__init__(
            f"{server_name}-lsp-reader",
            shutdown,
            stream,
            shutdown_timeout_seconds=shutdown_timeout_seconds,
        )
        self._messages = messages

    @override
    def read(self, stream):
        while True:
            message = _read_framed_message(stream)
            if message is None:
                return
            self._messages.put(message)

    @override
    def released(self):
        # However the read ended, a caller blocked in _receive() learns the
        # server is gone from this marker rather than from a timeout.
        self._messages.put(_SERVER_STOPPED)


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
        shutdown,
        reader_shutdown_timeout_seconds,
        request_timeout_seconds,
        wait_for_quiescence=False,
        environment=None,
    ):
        self._root = Path(root).resolve()
        self._command = command
        self._language_ids = dict(language_ids)
        self._diagnostics_kind = diagnostics_kind
        self._server_name = server_name
        self._initialization_options = initialization_options
        self._active_initialization_options = None
        self._request_timeout_seconds = request_timeout_seconds
        self._shutdown = shutdown
        self._reader_shutdown_timeout_seconds = reader_shutdown_timeout_seconds
        self._wait_for_quiescence = wait_for_quiescence
        self._environment = environment
        self._process = None
        self._messages = None
        self._reader = None
        self._next_id = 0
        self._documents = {}
        self._push_diagnostics = {}
        self._capabilities = None
        self._owner_lock = threading.Lock()
        self._owner = None
        self._operation = None
        self._closed = False

    def close(self):
        with shutdown_step(f"language server {self._server_name}"):
            with self._owner_lock:
                owner = self._owner
                self._owner = None
                self._closed = True
            if owner is not None:
                owner.stop()
                owner.close()

    def _call(self, action, cancel):
        operation = LspOperation(action)
        with cancel.blocking_on(operation):
            with self._owner_lock:
                if self._closed:
                    message = "language server is closed"
                    raise LspError(message)
                if self._owner is None:
                    self._owner = LspOwner(
                        self,
                        self._shutdown,
                        self._reader_shutdown_timeout_seconds,
                    )
                    self._owner.start()
                self._owner.submit(operation)
            if not operation.done.wait(self._request_timeout_seconds):
                operation.interrupt()
                operation.released.wait(self._reader_shutdown_timeout_seconds)
                message = (
                    f"{self._server_name} language server did not respond "
                    "within "
                    f"{self._request_timeout_seconds} seconds"
                )
                raise LspError(message)
            return operation.result()

    def declared_capabilities(self):
        diagnostics_kind = self._diagnostics_kind
        if callable(diagnostics_kind):
            diagnostics_kind = "pull-or-push"
        return {
            "server": self._server_name,
            "extensions": sorted(self._language_ids),
            "capabilities": json.loads(
                LSP_CAPABILITY_PROFILES.get(self._server_name, "{}")
            ),
            "position_encoding": "utf-16",
            "diagnostics_kind": diagnostics_kind,
        }

    def request_lsp(
        self, method, params, *, path=None, source_text=None, cancel
    ):
        return self._call(
            lambda: self._query(method, params, path, source_text), cancel
        )

    def request_lsp_with_documents(
        self, method, params, *, path=None, source_text=None, cancel
    ):
        def request():
            result = self._query(method, params, path, source_text)
            return result, dict(self._documents)

        return self._call(request, cancel)

    def _query(self, method, params, path, source_text):
        if path is None:
            self._start(None)
        else:
            path = Path(path).resolve()
            self._open_or_change(path, force=False, source_text=source_text)
        self._validate_method(method)
        return self._request(method, params)

    def _validate_method(self, method):
        assert self._capabilities is not None
        for _name, candidate, capability, *_ in LSP_TOOL_OPERATIONS:
            if candidate == method and not supports_capability(
                self._capabilities, capability
            ):
                message = (
                    f"{self._server_name} capability mismatch for {method}; "
                    "configured server does not match Clive's declared profile"
                )
                raise LspError(message)
        if method.startswith("textDocument/semanticTokens/"):
            declared = self.declared_capabilities()["capabilities"]
            expected = declared.get("semanticTokensProvider", {}).get("legend")
            actual = self._capabilities.get("semanticTokensProvider", {}).get(
                "legend"
            )
            if expected is not None and actual != expected:
                message = f"{self._server_name} semantic token legend mismatch"
                raise LspError(message)

    def _close_server(self):
        if self._process is None:
            return
        log.info(
            "language server stopping name=%s pid=%d",
            self._server_name,
            self._process.pid,
        )
        self._abandon_process()
        log.info("language server stopped name=%s", self._server_name)

    def supports(self, path):
        return Path(path).suffix.lower() in self._language_ids

    def synchronize(self, changes, *, cancel):
        changes = deepcopy(changes)
        return self._call(lambda: self._synchronize(changes), cancel)

    def _synchronize(self, changes):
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
                    diagnostics[str(target)] = self._diagnostics(target)
            elif self.supports(path) and path.is_file():
                diagnostics[str(path)] = self._diagnostics(path)
        return diagnostics

    def diagnostics(self, path, *, cancel):
        return self._call(lambda: self._diagnostics(path), cancel)

    def _diagnostics(self, path):
        started = time.monotonic()
        log.debug(
            "language diagnostics starting name=%s path=%s",
            self._server_name,
            path,
        )
        path = Path(path).resolve()
        self._open_or_change(path)
        uri = path.as_uri()
        if _resolved(self._diagnostics_kind, path) == "push":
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
            return self._normalized(path, result["items"])
        return self._push_diagnostics.get(uri, [])

    def _normalized(self, path, items):
        display_path = _display_diagnostic_path(self._root, path)
        return [_normalize_diagnostic(display_path, item) for item in items]

    def _start(self, path):
        if path is None and self._process is not None:
            return
        initialization_options = _resolved(self._initialization_options, path)
        if self._process is not None:
            if initialization_options == self._active_initialization_options:
                return
            self._close_server()
        self._active_initialization_options = initialization_options
        command = _resolved(self._command)
        environment = _resolved(self._environment)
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
                env=environment,
                start_new_session=True,
            )
        except OSError as error:
            message = (
                f"cannot start {self._server_name} language server: {error}"
            )
            raise LspError(message) from error
        self._messages = queue.Queue()
        if self._operation is not None:
            self._operation.attach(self._process, self._messages)
            self._operation.check()
        reader = LspReader(
            self._server_name,
            self._shutdown,
            self._process.stdout,
            self._messages,
            self._reader_shutdown_timeout_seconds,
        )
        self._reader = reader
        try:
            reader.start()
        except ValueError as error:
            self._abandon_process()
            message = f"cannot start {self._server_name} language server reader"
            raise LspError(message) from error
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
            "capabilities": json.loads(LSP_CLIENT_CAPABILITIES),
        }
        if self._wait_for_quiescence:
            parameters["capabilities"]["experimental"] = {
                "serverStatusNotification": True
            }
        if initialization_options is not None:
            parameters["initializationOptions"] = initialization_options
        initialized = self._request("initialize", parameters)
        if not isinstance(initialized, dict) or not isinstance(
            initialized.get("capabilities"), dict
        ):
            message = "language server returned invalid capabilities"
            raise LspError(message)
        capabilities = initialized["capabilities"]
        encoding = capabilities.get("positionEncoding", "utf-16")
        if encoding != "utf-16":
            message = f"language server selected unoffered encoding {encoding}"
            raise LspError(message)
        self._capabilities = deepcopy(capabilities)
        self._notify("initialized", {})
        if initialization_options is not None:
            self._notify(
                "workspace/didChangeConfiguration",
                {"settings": initialization_options},
            )
        if self._wait_for_quiescence:
            self._wait_until_quiescent()
        log.info("language server initialized name=%s", self._server_name)

    def _open_or_change(self, path, *, force=True, source_text=None):
        self._start(path)
        raw_text = path.read_bytes().decode("utf-8")
        if source_text is not None and raw_text != source_text:
            message = f"source changed before LSP request: {path}"
            raise LspSourceChanged(message)
        text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
        uri = path.as_uri()
        previous = self._documents.get(uri)
        if not force and previous is not None and previous.text == raw_text:
            return
        self._push_diagnostics.pop(uri, None)
        if previous is None:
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
            self._documents[uri] = DocumentSnapshot(0, raw_text)
            return
        version = previous.version + 1
        self._notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": version},
                "contentChanges": [{"text": text}],
            },
        )
        self._documents[uri] = DocumentSnapshot(version, raw_text)

    def _close(self, path):
        uri = path.as_uri()
        if uri not in self._documents:
            return
        self._notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        del self._documents[uri]
        self._push_diagnostics.pop(uri, None)

    def _wait_for_push(self, uri):
        deadline = time.monotonic() + self._request_timeout_seconds
        while uri not in self._push_diagnostics:
            remaining = self._remaining(
                deadline,
                f"{self._server_name} language server did not publish "
                f"diagnostics within {self._request_timeout_seconds} seconds",
            )
            self._handle_server_message(self._receive(remaining))
        return self._push_diagnostics[uri]

    def _wait_until_quiescent(self):
        deadline = time.monotonic() + self._request_timeout_seconds
        while True:
            remaining = self._remaining(
                deadline,
                f"{self._server_name} language server did not become "
                f"ready within {self._request_timeout_seconds} seconds",
            )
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

    def _request(self, method, params):
        started = time.monotonic()
        timeout = self._request_timeout_seconds
        deadline = started + timeout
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
            remaining = self._remaining(
                deadline, f"{self._server_name} request timed out: {method}"
            )
            message = self._receive(remaining)
            if message.get("id") == request_id and "method" not in message:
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
            self._push_diagnostics[params["uri"]] = self._normalized(
                _uri_path(params["uri"]), params.get("diagnostics", [])
            )
        if "id" in message and method is not None:
            if method in {
                "client/registerCapability",
                "client/unregisterCapability",
            }:
                disabled = "dynamic capabilities are disabled"
                self._respond(
                    message["id"], error={"code": -32602, "message": disabled}
                )
                return
            if method == "workspace/workspaceFolders":
                result = [{"name": self._root.name, "uri": self._root.as_uri()}]
            else:
                result = _server_request_result(
                    message, self._active_initialization_options
                )
            self._respond(message["id"], result=result)

    def _respond(self, request_id, **reply):
        self._send({"jsonrpc": "2.0", "id": request_id, **reply})

    def _send(self, payload):
        if self._operation is not None:
            self._operation.check()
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

    def _remaining(self, deadline, timeout_message):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self._abandon_process()
            raise LspError(timeout_message)
        return remaining

    def _abandon_process(self):
        process = self._process
        if process is None:
            return
        self._process = None
        reader = self._reader
        self._reader = None
        self._messages = None
        self._active_initialization_options = None
        self._documents.clear()
        self._push_diagnostics.clear()
        if self._operation is not None:
            self._operation.detach()
        try:
            if process.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=self._reader_shutdown_timeout_seconds)
        finally:
            if reader is not None:
                reader.close()


class LspMode:
    def __init__(
        self,
        *server,
        shutdown,
        reader_shutdown_timeout_seconds,
        pre_install=None,
        **server_options,
    ):
        """Serve the first language server; server takes add_server's form."""
        self._pre_install = pre_install
        self._shutdown = shutdown
        self._reader_shutdown_timeout_seconds = reader_shutdown_timeout_seconds
        self._servers = []
        self.add_server(*server, **server_options)

    def pre_install(self):
        if self._pre_install is not None:
            self._pre_install()

    def declared_capabilities(self):
        return tuple(server.declared_capabilities() for server in self._servers)

    def request_lsp(
        self,
        server_name,
        method,
        params,
        *,
        path=None,
        source_text=None,
        cancel,
    ):
        server = self._request_server(server_name, path, cancel)
        return server.request_lsp(
            method, params, path=path, source_text=source_text, cancel=cancel
        )

    def request_lsp_with_documents(
        self,
        server_name,
        method,
        params,
        *,
        path=None,
        source_text=None,
        cancel,
    ):
        server = self._request_server(server_name, path, cancel)
        return server.request_lsp_with_documents(
            method, params, path=path, source_text=source_text, cancel=cancel
        )

    def _request_server(self, server_name, path, cancel):
        for server in self._servers:
            if server._server_name == server_name:
                if path is not None and not server.supports(path):
                    message = f"{server_name} does not accept this file type"
                    raise ValueError(message)
                # Managed installation has its own configured deadline. It is
                # lazy and finishes before the LSP request budget starts.
                if cancel.is_cancelled:
                    message = "language server operation interrupted"
                    raise LspError(message)
                self.pre_install()
                return server
        message = f"unknown language server: {server_name}"
        raise ValueError(message)

    def add_server(self, *server, **options):
        """Add an LspLanguageServer sharing this mode's shutdown settings."""
        self._servers.append(
            LspLanguageServer(
                *server,
                shutdown=self._shutdown,
                reader_shutdown_timeout_seconds=(
                    self._reader_shutdown_timeout_seconds
                ),
                **options,
            )
        )

    def notify_changes(self, event, *, cancel):
        changes = []
        for change in event["changes"]:
            target = Path(change.get("moved_to", change["path"]))
            source = Path(change["path"])
            for server in self._servers:
                if server.supports(target) or server.supports(source):
                    changes.append(change)
                    break
        if not changes:
            return {}
        if cancel.is_cancelled:
            message = "language server operation interrupted"
            raise LspError(message)
        self.pre_install()
        diagnostics = {}
        errors = []
        for server in self._servers:
            try:
                server_diagnostics = server.synchronize(changes, cancel=cancel)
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

    def diagnostics(self, path, *, cancel):
        path = Path(path)
        servers = [server for server in self._servers if server.supports(path)]
        if not servers:
            return None
        if cancel.is_cancelled:
            message = "language server operation interrupted"
            raise LspError(message)
        self.pre_install()
        diagnostics = []
        errors = []
        for server in servers:
            try:
                diagnostics.extend(server.diagnostics(path, cancel=cancel))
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


def _resolved(setting, *arguments):
    """Return a fixed setting, or compute one that varies per use."""
    return setting(*arguments) if callable(setting) else setting


def _read_framed_message(stdout):
    """Read one frame, or None once the server can offer no next message.

    Errors from the stream itself propagate, so StreamReaderThread can
    tell a reader that was stopped from a server that faulted. Framing
    the server got wrong is decided here instead: there is no next
    message either way, and it is not this thread failing.
    """
    length = None
    while True:
        line = stdout.readline()
        if not line:
            return None
        if line == b"\r\n":
            break
        try:
            name, _, value = line.decode("ascii").partition(":")
        except UnicodeDecodeError:
            return None
        if name.lower() != "content-length":
            continue
        try:
            length = int(value.strip())
        except ValueError:
            return None
    if length is None:
        return None
    body = stdout.read(length)
    if len(body) < length:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def _server_request_result(message, settings):
    if message.get("method") == "workspace/applyEdit":
        return {
            "applied": False,
            "failureReason": "LSP tools return proposed edits; use fs to apply",
        }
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
    try:
        for key in section.split("."):
            value = value[key]
    except KeyError, TypeError:
        return None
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
