import base64
import binascii
import json
import logging
import os
import queue
import re
import secrets
import signal
import stat
import subprocess
import threading
import time
import webbrowser
from contextlib import contextmanager
from contextlib import suppress
from copy import deepcopy
from functools import partial
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from importlib.metadata import version
from pathlib import Path
from typing import override
from urllib.error import HTTPError
from urllib.parse import parse_qs
from urllib.parse import urlencode
from urllib.parse import urlsplit
from urllib.request import Request
from uuid import uuid4

from clive.constants import LOOPBACK_HOSTS
from clive.constants import MCP_AUTH_FILENAME
from clive.constants import MCP_CLIENT_NAME
from clive.constants import NONINTERACTIVE_PAGER_ENVIRONMENT
from clive.constants import PREFIX_LOG_FILENAME
from clive.constants import TOOL_KEY_FIELD
from clive.providers.http import _cancellable_opener
from clive.providers.http import Cancellation
from clive.providers.http import external_http_response
from clive.providers.http import iter_server_sent_events
from clive.providers.oauth import pkce_pair
from clive.providers.private_file import write_private_json
from clive.tools.arguments import offered_tool_definition
from clive.tools.arguments import ToolInputError
from clive.tools.catalog import RefreshingToolClient
from clive.tools.catalog import StaticToolClient
from clive.tools.catalog import ToolEntry
from clive.tools.mcp_cache import catalog_revision
from clive.tools.result import ToolResult
from clive.tools.tool import AICallableTool
from clive.tools.tool import ResultPresentation
from clive.tools.tool import safe_display_text
from clive.tools.tool import tool_failure_summary
from clive.worker_thread import InterruptibleThread
from clive.worker_thread import shutdown_step
from clive.worker_thread import StreamReaderThread
from clive.worker_thread import WorkScope

log = logging.getLogger(__name__)

_RESOURCE_METADATA = re.compile(r'resource_metadata="([^"]+)"')
_TOOL_CHARACTER = re.compile(r"[^A-Za-z0-9_-]")
_OPENAI_CITATION = re.compile(r"\ue200cite\ue202([^\ue200\ue201]+)\ue201")
_MCP_IMAGE_MAX_BYTES = 32 * 1024 * 1024
_MCP_IMAGE_MAX_COUNT = 5


class McpError(RuntimeError):
    pass


def _remote_error_reason(error):
    try:
        result = json.loads(error)
    except RecursionError:
        return None
    except ValueError:
        result = None
    if isinstance(result, dict):
        error = result
        while isinstance(error, dict):
            error = (
                error.get("error")
                or error.get("reason")
                or error.get("message")
            )
    return safe_display_text(error, fallback="") or None


class McpStatusTool(AICallableTool):
    def __init__(self, statuses):
        definition = _mcp_status_tool()
        super().__init__(
            definition["name"],
            definition["description"],
            definition["parameters"],
        )
        self._statuses = statuses

    def present_compact(self, arguments, output, *, detail_path=None):
        if output.failed:
            reason = tool_failure_summary(output) or "MCP status request failed"
            return self._status_error(arguments, reason, detail_path)
        if output.details is None:
            return self._status_error(
                arguments, "invalid MCP status response", detail_path
            )
        rows = []
        for server in output.details["servers"]:
            name = safe_display_text(
                server.get("name"), fallback="unknown server"
            )
            status = safe_display_text(
                server.get("status"), fallback="unknown status"
            )
            tools = server.get("tools")
            suffix = (
                f" ({tools} tools)" if type(tools) is int and tools >= 0 else ""
            )
            rows.append(f"{name}: {status}{suffix}")
            for field, label in (
                ("error", "Error"),
                ("catalog_error", "Catalog error"),
                ("auth_error", "Authentication error"),
            ):
                if field in server:
                    reason = safe_display_text(
                        server[field], fallback="details unavailable"
                    )
                    rows.append(f"  {label}: {reason}")
        if not rows:
            rows.append("No MCP servers configured.")
        rows.append(f"Full context: {detail_path or PREFIX_LOG_FILENAME}")
        return ResultPresentation("text", "\n".join(rows))

    def _status_error(self, arguments, reason, detail_path):
        key = arguments.get(TOOL_KEY_FIELD, self.name)
        key = safe_display_text(key, fallback=self.name)
        detail = detail_path or PREFIX_LOG_FILENAME
        return ResultPresentation(
            "error", f"{reason}\nFull context: {detail}", key
        )

    def from_dict(self, fields, inputs):
        if fields:
            message = "arguments must be an empty object"
            raise ToolInputError(mcp_call_error(message))
        return McpStatusTool(self._statuses)

    def execute(self, cancel, output_path=None):
        if cancel.is_cancelled:
            message = "tool call interrupted"
            return ToolResult(message, failed=True, failure_summary=message)
        return ToolResult.from_details({"servers": self._statuses()})


class McpAuthStore:
    """Own persistent OAuth credentials for configured MCP servers."""

    def __init__(self, path=None):
        self._path = self.default_path() if path is None else Path(path)
        self._lock = threading.Lock()

    @staticmethod
    def default_path():
        data_home = os.environ.get("XDG_DATA_HOME")
        if data_home and Path(data_home).is_absolute():
            root = Path(data_home)
        else:
            root = Path.home() / ".local" / "share"
        return root / "clive" / MCP_AUTH_FILENAME

    def get(self, name, url):
        with self._lock:
            item = self._read().get(name)
        if not isinstance(item, dict) or item.get("server_url") != url:
            return {}
        return item

    def set(self, name, url, item):
        with self._lock:
            values = self._read()
            values[name] = {**item, "server_url": url}
            write_private_json(self._path, values)

    def _read(self):
        try:
            value = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError, ValueError:
            return {}
        return value if isinstance(value, dict) else {}


class OAuthCallback:
    def __init__(self, timeout_seconds, poll_seconds, operation):
        self._result = {}
        self._poll_seconds = poll_seconds
        self._operation = operation
        result = self._result

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                self.request.settimeout(operation.remaining())
                operation.attach_socket(self.request)
                super().setup()

            def do_GET(self):
                request = urlsplit(self.path)
                if request.path != "/mcp/oauth/callback":
                    self.send_error(404)
                    return
                parameters = parse_qs(request.query)
                for key in ("code", "state", "error", "error_description"):
                    if key in parameters:
                        result[key] = parameters[key][0]
                body = b"Authorization complete. Return to Clive."
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self._server.timeout = min(poll_seconds, timeout_seconds)
        self._timeout_seconds = timeout_seconds

    def __enter__(self):
        return self

    def __exit__(self, _error_type, _error, _traceback):
        self._server.server_close()
        return False

    @property
    def redirect_uri(self):
        return f"http://127.0.0.1:{self._server.server_port}/mcp/oauth/callback"

    def wait(self, state):
        deadline = time.monotonic() + self._timeout_seconds
        try:
            self._operation.attach_socket(self._server.socket)
            while not self._result and time.monotonic() < deadline:
                self._server.timeout = min(
                    self._poll_seconds,
                    max(0, deadline - time.monotonic()),
                    self._operation.remaining(),
                )
                self._server.handle_request()
        finally:
            self._server.server_close()
        if self._result.get("state") != state:
            message = "invalid OAuth state"
            raise McpError(message)
        if "error" in self._result:
            message = self._result.get(
                "error_description", self._result["error"]
            )
            raise McpError(message)
        code = self._result.get("code")
        if not code:
            message = "MCP OAuth callback timed out"
            raise TimeoutError(message)
        return code


class McpOAuth:
    def __init__(
        self, name, url, user_agent, timeout_seconds, store, *, oauth_config
    ):
        self._name = name
        self._url = url
        self._user_agent = user_agent
        self._timeout = timeout_seconds
        self._store = store
        self._callback_poll_seconds = oauth_config["callback_poll_seconds"]
        self._refresh_margin_seconds = oauth_config["refresh_margin_seconds"]

    def credentials(self, operation):
        saved = self._store.get(self._name, self._url)
        token = saved.get("token")
        if not isinstance(token, dict):
            return None, None
        expires_at = token.get("expires_at")
        if (
            isinstance(expires_at, int | float)
            and expires_at <= time.time() + self._refresh_margin_seconds
            and isinstance(token.get("refresh_token"), str)
        ):
            token = self._refresh(saved, operation)
        access_token = token.get("access_token")
        authorization = (
            f"Bearer {access_token}" if isinstance(access_token, str) else None
        )
        return authorization, _expires_at(token)

    def authenticate(self, challenge, operation):
        resource_metadata = self._resource_metadata(challenge, operation)
        authorization_server = _first_string(
            resource_metadata, "authorization_servers"
        )
        if authorization_server is None:
            message = "OAuth metadata has no authorization server"
            raise McpError(message)
        metadata = self._authorization_metadata(authorization_server, operation)
        with OAuthCallback(
            self._timeout, self._callback_poll_seconds, operation
        ) as callback:
            return self._authorize(
                resource_metadata, metadata, callback, operation
            )

    def _authorize(self, resource_metadata, metadata, callback, operation):
        saved = self._store.get(self._name, self._url)
        client = saved.get("client")
        if not isinstance(client, dict) or not isinstance(
            client.get("client_id"), str
        ):
            client = self._register(metadata, callback.redirect_uri, operation)
        verifier, challenge_value = pkce_pair(64)
        state = secrets.token_urlsafe(32)
        scope = _scope(resource_metadata, metadata)
        fields = {
            "response_type": "code",
            "client_id": client["client_id"],
            "redirect_uri": callback.redirect_uri,
            "code_challenge": challenge_value,
            "code_challenge_method": "S256",
            "state": state,
            "resource": self._url,
        }
        if scope:
            fields["scope"] = scope
        authorization_endpoint = _required_string(
            metadata, "authorization_endpoint"
        )
        separator = "&" if "?" in authorization_endpoint else "?"
        authorization_url = (
            f"{authorization_endpoint}{separator}{urlencode(fields)}"
        )
        webbrowser.open(authorization_url)
        code = callback.wait(state)
        token = self._token_request(
            metadata,
            client,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": callback.redirect_uri,
                "code_verifier": verifier,
                "resource": self._url,
            },
            operation,
        )
        operation.remaining()
        self._store.set(
            self._name,
            self._url,
            {"client": client, "metadata": metadata, "token": token},
        )
        return f"Bearer {token['access_token']}", _expires_at(token)

    def _resource_metadata(self, challenge, operation):
        match = _RESOURCE_METADATA.search(challenge or "")
        candidates = []
        if match is not None:
            candidates.append(match.group(1))
        parsed = urlsplit(self._url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        candidates.extend([
            f"{origin}/.well-known/oauth-protected-resource{parsed.path}",
            f"{origin}/.well-known/oauth-protected-resource",
        ])
        return _first_json(candidates, self._user_agent, operation)

    def _authorization_metadata(self, issuer, operation):
        parsed = urlsplit(issuer)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        candidates = [
            f"{origin}/.well-known/oauth-authorization-server{parsed.path}",
            f"{issuer.rstrip('/')}/.well-known/openid-configuration",
        ]
        return _first_json(candidates, self._user_agent, operation)

    def _register(self, metadata, redirect_uri, operation):
        endpoint = metadata.get("registration_endpoint")
        if not isinstance(endpoint, str):
            message = (
                "authorization server does not support dynamic registration"
            )
            raise McpError(message)
        return _post_form_or_json(
            endpoint,
            {
                "client_name": "Clive",
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
            self._user_agent,
            json_body=True,
            operation=operation,
        )

    def _token_request(self, metadata, client, fields, operation):
        fields["client_id"] = client["client_id"]
        if isinstance(client.get("client_secret"), str):
            fields["client_secret"] = client["client_secret"]
        response = _post_form_or_json(
            _required_string(metadata, "token_endpoint"),
            fields,
            self._user_agent,
            operation=operation,
        )
        access_token = _required_string(response, "access_token")
        result = {**response, "access_token": access_token}
        expires_in = result.get("expires_in")
        if isinstance(expires_in, int | float):
            result["expires_at"] = time.time() + expires_in
        return result

    def _refresh(self, saved, operation):
        token = saved["token"]
        refreshed = self._token_request(
            saved["metadata"],
            saved["client"],
            {
                "grant_type": "refresh_token",
                "refresh_token": token["refresh_token"],
                "resource": self._url,
            },
            operation,
        )
        if "refresh_token" not in refreshed:
            refreshed["refresh_token"] = token["refresh_token"]
        self._store.set(self._name, self._url, {**saved, "token": refreshed})
        return refreshed


class McpStdioReader(StreamReaderThread):
    """Hand each JSON-RPC response to whichever request is waiting on it."""

    def __init__(
        self, name, shutdown, stream, responses, *, shutdown_timeout_seconds
    ):
        super().__init__(
            f"{_sanitize(name)}-mcp-stdio-reader",
            shutdown,
            stream,
            shutdown_timeout_seconds=shutdown_timeout_seconds,
        )
        self._responses = responses

    @override
    def read(self, stream):
        for line in stream:
            try:
                value = json.loads(line)
            except ValueError:
                log.warning("discarding invalid MCP stdio message")
                continue
            if isinstance(value, dict) and "id" in value:
                self._responses.put(value)


class McpStderrReader(StreamReaderThread):
    """Copy a server's diagnostics into Clive's log."""

    def __init__(self, name, shutdown, stream, *, shutdown_timeout_seconds):
        super().__init__(
            f"{_sanitize(name)}-mcp-stderr-reader",
            shutdown,
            stream,
            shutdown_timeout_seconds=shutdown_timeout_seconds,
        )

    @override
    def read(self, stream):
        for line in stream:
            log.info("MCP stderr: %s", line.rstrip())


class StdioTransport:
    def __init__(
        self,
        name,
        command,
        cwd,
        environment,
        shutdown,
        *,
        shutdown_timeout_seconds,
    ):
        process_environment = {
            **os.environ,
            **environment,
            **dict(NONINTERACTIVE_PAGER_ENVIRONMENT),
        }
        self._process = subprocess.Popen(
            command,
            cwd=cwd,
            env=process_environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            start_new_session=True,
        )
        self._shutdown_timeout = shutdown_timeout_seconds
        self.requests = WorkScope(lambda resource: resource.interrupt())
        self._condition = threading.Condition()
        self._active = False
        self._close_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._responses = queue.Queue()
        self._readers = (
            McpStdioReader(
                name,
                shutdown,
                self._process.stdout,
                self._responses,
                shutdown_timeout_seconds=shutdown_timeout_seconds,
            ),
            McpStderrReader(
                name,
                shutdown,
                self._process.stderr,
                shutdown_timeout_seconds=shutdown_timeout_seconds,
            ),
        )
        try:
            for reader in self._readers:
                reader.start()
        except BaseException:
            # A transport whose readers never started can answer nothing,
            # so the process it just spawned must not outlive this call.
            self.close()
            raise

    def operation(self, timeout):
        return McpRequest(timeout, self._condition)

    def availability_error(self):
        return None

    def request(self, payload, operation):
        with self._condition:
            while self._active:
                self._condition.wait(operation.remaining())
            operation.remaining()
            self._active = True
        try:
            return self._request(payload, operation)
        finally:
            with self._condition:
                self._active = False
                self._condition.notify_all()

    def _request(self, payload, operation):
        if self._process.poll() is not None:
            message = f"MCP process exited with {self._process.returncode}"
            raise McpError(message)
        assert self._process.stdin is not None
        data = json.dumps(payload, separators=(",", ":")) + "\n"
        # Killing the reader's process group pulls a blocked pipe write out
        # without taking the buffered stream lock held by this thread.
        with operation.interrupt_with(self.interrupt), self._write_lock:
            operation.remaining()
            self._process.stdin.write(data)
            self._process.stdin.flush()
        if "id" not in payload:
            return None
        wake = partial(self._responses.put, {"id": payload["id"]})
        with operation.interrupt_with(wake):
            while True:
                try:
                    response = self._responses.get(
                        timeout=operation.remaining()
                    )
                except queue.Empty as error:
                    message = "MCP request timed out"
                    raise TimeoutError(message) from error
                operation.remaining()
                if response is None:
                    message = "MCP request interrupted by shutdown"
                    raise McpError(message)
                if response.get("id") == payload["id"]:
                    return response

    def interrupt(self):
        # Shutdown abandons a connect still in flight. Killing the group
        # EOFs the pipes so the readers can exit, and the sentinel wakes
        # a request waiting on a response that can no longer arrive.
        if self._process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(self._process.pid, signal.SIGKILL)
        self._responses.put(None)
        self.requests.cancel()

    def close(self):
        # Session shutdown has already abandoned this server's work. Kill the
        # group immediately rather than spending its request timeout waiting
        # for wrappers and descendants to cooperate with graceful termination.
        self.interrupt()
        with self._close_lock:
            self._process.wait(timeout=self._shutdown_timeout)
            with self._write_lock:
                if self._process.stdin is not None:
                    self._process.stdin.close()
        # The complete process group must close its inherited pipe writers
        # before a buffered text reader can exit. Closing the reader's stream
        # from this thread can deadlock on the buffer lock held by readline().
        for reader in self._readers:
            reader.close()


class StreamableHttpTransport:
    def __init__(
        self,
        name,
        url,
        headers,
        user_agent,
        timeout_seconds,
        auth_store,
        *,
        oauth_config,
        protocol_version,
        subscription_auth=None,
        force_login=False,
    ):
        _validate_url(url)
        self._protocol_version = protocol_version
        self._url = url
        header_user_agent = None
        self._headers = {}
        for key, value in headers.items():
            if key.lower() == "user-agent":
                if header_user_agent is None:
                    header_user_agent = value
            else:
                self._headers[key] = value
        self._user_agent = user_agent or header_user_agent
        self.requests = WorkScope(lambda resource: resource.interrupt())
        self._ready = threading.Event()
        self._needs_auth = threading.Event()
        self._expires_at = None
        self._ready_headers = ()
        self._session_id = None
        self._subscription_auth = subscription_auth
        self._force_login = force_login
        has_auth = subscription_auth is not None or any(
            key.lower() == "authorization" for key in headers
        )
        if has_auth:
            self._oauth = None
        else:
            self._oauth = McpOAuth(
                name,
                url,
                self._user_agent,
                timeout_seconds,
                auth_store,
                oauth_config=oauth_config,
            )

    def operation(self, timeout):
        # HTTP owns each response directly; no shared request gate or queue.
        return McpRequest(timeout, threading.Condition())

    def request(self, payload, operation):
        if payload["method"] == "initialize":
            return self._initialize(payload, operation)
        self._require_ready()
        if self._subscription_auth is not None:
            try:
                return self._post(
                    payload, self._subscription_headers(operation), operation
                )
            except McpUnauthorized as error:
                message = "MCP subscription authentication rejected (HTTP 401)"
                raise McpError(message) from error
        try:
            return self._post(payload, dict(self._ready_headers), operation)
        except McpUnauthorized:
            self._needs_auth.set()
            self._require_ready()

    def _initialize(self, payload, operation):
        if self._ready.is_set():
            message = "MCP HTTP endpoint is already initialized"
            raise McpError(message)
        if self._subscription_auth is not None:
            try:
                response = self._post(
                    payload, self._subscription_headers(operation), operation
                )
            except McpUnauthorized as error:
                message = "MCP subscription authentication rejected (HTTP 401)"
                raise McpError(message) from error
            self._ready.set()
            return response
        if self._oauth is None:
            try:
                response = self._post(
                    payload, self._request_headers(None), operation
                )
            except McpUnauthorized as error:
                message = "MCP configured authentication rejected (HTTP 401)"
                raise McpError(message) from error
            self._ready_headers = tuple(self._request_headers(None).items())
            self._ready.set()
            return response
        if self._force_login:
            authorization, expires_at = self._oauth.authenticate(
                None, operation
            )
        else:
            authorization, expires_at = self._oauth.credentials(operation)
            if expires_at is not None and expires_at <= time.time():
                authorization, expires_at = self._oauth.authenticate(
                    None, operation
                )
        try:
            response = self._post(
                payload, self._request_headers(authorization), operation
            )
        except McpUnauthorized as error:
            authorization, expires_at = self._oauth.authenticate(
                error.challenge, operation
            )
            response = self._post(
                payload, self._request_headers(authorization), operation
            )
        # Startup is the only writer. Publish a complete immutable snapshot
        # before discovery exposes any tools to concurrent callers.
        self._ready_headers = tuple(
            self._request_headers(authorization).items()
        )
        self._expires_at = expires_at
        self._ready.set()
        self._require_ready()
        return response

    def _require_ready(self):
        error = self.availability_error()
        if error is not None:
            raise McpError(error)

    def availability_error(self):
        if not self._ready.is_set():
            return "MCP HTTP endpoint is not authenticated and initialized"
        if self._expires_at is not None and self._expires_at <= time.time():
            self._needs_auth.set()
        if self._needs_auth.is_set():
            return (
                "MCP endpoint requires reauthentication; "
                "use /mcp to reconnect or log in"
            )
        return None

    def interrupt(self):
        self.requests.cancel()

    def close(self):
        # Remote session expiry belongs to the server. Process exit must not
        # wait on network cleanup after local work has already finished.
        self.interrupt()

    def _post(self, payload, headers, operation):
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request = Request(self._url, data=body, headers=headers, method="POST")
        try:
            with operation.open(request) as response:
                return self._read_response(payload, response)
        except HTTPError as error:
            if error.code == 401:
                with error:
                    raise McpUnauthorized(
                        error.headers.get("WWW-Authenticate", "")
                    ) from error
            with error:
                detail = error.read().decode("utf-8", errors="replace")
            message = f"HTTP {error.code}: {detail}"
            raise McpError(message) from error

    def _read_response(self, payload, response):
        session_id = response.headers.get("Mcp-Session-Id")
        if session_id and payload["method"] == "initialize":
            self._session_id = session_id
        if "id" not in payload:
            return None
        content_type = response.headers.get_content_type()
        if content_type == "text/event-stream":
            for item in iter_server_sent_events(response):
                if item.get("id") == payload["id"]:
                    return item
            message = "MCP stream ended without a response"
            raise McpError(message)
        value = json.load(response)
        if not isinstance(value, dict):
            message = "MCP response must be an object"
            raise McpError(message)
        if value.get("id") != payload["id"]:
            message = "MCP response ID does not match its request"
            raise McpError(message)
        return value

    def _request_headers(self, authorization):
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": self._protocol_version,
            "User-Agent": self._user_agent,
            **self._headers,
        }
        if self._session_id is not None:
            headers["Mcp-Session-Id"] = self._session_id
        if authorization is not None:
            headers["Authorization"] = authorization
        return headers

    def _subscription_headers(self, operation):
        operation.remaining()
        assert self._subscription_auth is not None
        auth, account_id = self._subscription_auth
        credentials = auth.valid_credentials()
        operation.remaining()
        if credentials.account_id != account_id:
            message = "MCP subscription account changed; restart the session"
            raise McpError(message)
        headers = {}
        for key, value in self._request_headers(None).items():
            if key.lower() in {"authorization", "chatgpt-account-id"}:
                continue
            headers[key] = value
        headers["Authorization"] = f"Bearer {credentials.access_token}"
        headers["ChatGPT-Account-ID"] = account_id
        return headers


class McpUnauthorized(Exception):
    def __init__(self, challenge):
        self.challenge = challenge


class McpRequest:
    """Own a request's deadline and socket, never another request's socket."""

    def __init__(self, timeout, condition):
        self._timeout = timeout
        self._deadline = time.monotonic() + timeout
        self._condition = condition
        self._finished = threading.Event()
        self._error = None
        self._interrupt = None
        self._socket_cancel = Cancellation()
        self._watcher = None

    def remaining(self):
        with self._condition:
            error = self._error
        if error == "interrupted":
            message = "MCP request interrupted"
            raise McpError(message)
        remaining = self._deadline - time.monotonic()
        if error == "timed out" or remaining <= 0:
            message = "MCP request timed out"
            raise TimeoutError(message)
        return remaining

    def interrupt(self):
        self._stop("interrupted")

    def _stop(self, reason):
        with self._condition:
            if self._finished.is_set() or self._error is not None:
                return
            self._error = reason
            self._socket_cancel.cancel()
            if self._interrupt is not None:
                self._interrupt()
            self._condition.notify_all()

    @contextmanager
    def interrupt_with(self, interrupt):
        # Switching phases and pulling the resource share the connection's
        # condition. An old phase can never interrupt its replacement.
        with self._condition:
            self.remaining()
            self._interrupt = interrupt
        try:
            yield
        finally:
            with self._condition:
                self._interrupt = None

    def __enter__(self):
        self.remaining()
        self._watcher = threading.Thread(
            target=self._watch, name="mcp-request-deadline", daemon=True
        )
        self._watcher.start()
        return self

    def __exit__(self, _error_type, _error, _traceback):
        with self._condition:
            self._finished.set()
        if self._watcher is not None:
            self._watcher.join(self._timeout)
        self._socket_cancel.detach()
        self.remaining()
        return False

    def _watch(self):
        remaining = max(0, self._deadline - time.monotonic())
        if not self._finished.wait(remaining):
            self._stop("timed out")

    def open(self, request):
        opener = _cancellable_opener(self._socket_cancel)
        return external_http_response(
            request, timeout=self.remaining(), opener=opener.open
        )

    def attach_socket(self, peer):
        self._socket_cancel.attach_socket(peer)


class McpConnection:
    def __init__(self, transport, timeout_seconds, cancel, *, protocol_version):
        self._transport = transport
        self._timeout = timeout_seconds
        result = self.request(
            "initialize",
            {
                "protocolVersion": protocol_version,
                "capabilities": {},
                "clientInfo": {
                    "name": MCP_CLIENT_NAME,
                    "version": version("clive"),
                },
            },
            cancel,
        )
        self.server_info = result.get("serverInfo", {})
        self._perform(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}, cancel
        )

    def _perform(self, payload, cancel):
        operation = self._transport.operation(self._timeout)
        with (
            operation,
            self._transport.requests.blocking_on(operation),
            cancel.blocking_on(operation),
        ):
            operation.remaining()
            return self._transport.request(payload, operation)

    def request(self, method, params, cancel):
        response = self._perform(
            {
                "jsonrpc": "2.0",
                "id": uuid4().hex,
                "method": method,
                "params": params,
            },
            cancel,
        )
        if not isinstance(response, dict):
            message = "MCP request received no response"
            raise McpError(message)
        if "error" in response:
            error = response["error"]
            if isinstance(error, dict):
                message = error.get("message", str(error))
            else:
                message = str(error)
            raise McpError(message)
        result = response.get("result")
        if not isinstance(result, dict):
            message = "MCP result must be an object"
            raise McpError(message)
        return result

    def tools(self, cancel):
        tools = []
        cursor = None
        seen = set()
        while True:
            params = {} if cursor is None else {"cursor": cursor}
            result = self.request("tools/list", params, cancel)
            page = result.get("tools")
            if not isinstance(page, list):
                message = "tools/list result must contain an array"
                raise McpError(message)
            tools.extend(page)
            cursor = result.get("nextCursor")
            if cursor is None:
                return tools
            if not isinstance(cursor, str) or cursor in seen:
                message = "tools/list returned an invalid cursor"
                raise McpError(message)
            seen.add(cursor)

    def call(self, name, arguments, cancel):
        return self.request(
            "tools/call", {"name": name, "arguments": arguments}, cancel
        )

    def interrupt(self):
        self._transport.interrupt()

    def availability_error(self):
        return self._transport.availability_error()

    def close(self):
        self._transport.close()


class McpWorker(InterruptibleThread):
    def __init__(self, name, action, shutdown, *, shutdown_timeout_seconds):
        super().__init__(
            name, shutdown, shutdown_timeout_seconds=shutdown_timeout_seconds
        )
        self._action = action

    @override
    def work(self):
        try:
            scope = self.begin_work()
        except ValueError:
            return
        try:
            self._action(scope)
        finally:
            self.end_work(scope)

    @override
    def interrupt(self, resource):
        resource.interrupt()

    @override
    def close(self):
        """A stopped worker cannot publish after its owner closes."""


def _live_catalog_revision(definitions):
    normalized = []
    for definition in definitions:
        if isinstance(definition, dict) and "inputSchema" not in definition:
            definition = {**definition, "inputSchema": {"type": "object"}}
        normalized.append(definition)
    return catalog_revision(normalized)


class McpConnectionCatalog:
    def __init__(self, connection, definitions):
        self.connection = connection
        self._lock = threading.RLock()
        self._retired = False
        self._tools, self._revision = _live_catalog_revision(definitions)
        self._error = None
        self._next_observation = 0
        self._accepted_observation = 0

    @contextmanager
    def publish(self, revision=None):
        with self._lock:
            if self._retired:
                message = "MCP connection changed; refresh with mcp_help"
                raise McpError(message)
            if revision is not None and revision != self._revision:
                message = "MCP catalog changed; refresh with mcp_help"
                raise McpError(message)
            yield

    def retire(self):
        with self._lock:
            self._retired = True

    def snapshot(self):
        with self.publish():
            return deepcopy(self._tools), self._revision

    def definitions(self, _cancel):
        return self.snapshot()[0]

    @property
    def revision(self):
        with self.publish():
            return self._revision

    def resolve(self, server, tool, revision):
        with self.publish(revision):
            tool_exists = any(item["name"] == tool for item in self._tools)
            if not tool_exists:
                message = f"unknown MCP tool {server}/{tool}"
                raise McpError(message)
            return self.connection

    def refresh(self, cancel):
        with self.publish():
            self._next_observation += 1
            observation = self._next_observation
        tools, revision = _live_catalog_revision(self.connection.tools(cancel))
        with self.publish():
            if observation > self._accepted_observation:
                self._accepted_observation = observation
                self._tools, self._revision = tools, revision
            return deepcopy(self._tools)

    @property
    def error(self):
        with self._lock:
            return self._error

    def record_error(self, error):
        with self._lock:
            if not self._retired:
                self._error = error


class McpConnections:
    """Own connections and live catalogs for the configured MCP servers."""

    def __init__(
        self,
        definitions,
        workspace,
        auth_store=None,
        *,
        shutdown,
        shutdown_timeout_seconds,
        oauth_config,
        protocol_version,
        catalog_ready,
        subscription_auths=None,
    ):
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._catalog_ready = catalog_ready
        self._closed = threading.Event()
        self._connections = {}
        self._servers = {}
        self._definitions = deepcopy(definitions)
        self._workspace = workspace
        self._store = McpAuthStore() if auth_store is None else auth_store
        self._reconnects = {}
        self._shutdown = shutdown
        self._oauth_config = dict(oauth_config)
        self._protocol_version = protocol_version
        self._subscription_auths = dict(subscription_auths or {})
        self._shutdown_timeout_seconds = shutdown_timeout_seconds
        self._statuses = {}
        for name, config in sorted(definitions.items()):
            status = "connecting" if config["enabled"] else "disabled"
            self._statuses[name] = {
                "name": name,
                "type": config["type"],
                "status": status,
                "tools": 0,
            }
        self._starters = {}
        for server_name in sorted(definitions):
            config = self._definitions[server_name]
            if not config["enabled"]:
                continue
            starter = McpWorker(
                f"mcp-start-{_sanitize(server_name)}",
                partial(
                    self._start_server,
                    server_name,
                    config,
                    workspace,
                    self._store,
                ),
                shutdown,
                shutdown_timeout_seconds=shutdown_timeout_seconds,
            )
            self._starters[server_name] = starter
            starter.start()

    def _start_server(
        self, server_name, config, workspace, store, scope, *, force_login=False
    ):
        connection = None
        try:
            connection = _connect(
                server_name,
                config,
                workspace,
                store,
                scope,
                self._shutdown,
                shutdown_timeout_seconds=self._shutdown_timeout_seconds,
                oauth_config=self._oauth_config,
                protocol_version=self._protocol_version,
                subscription_auth=self._subscription_auths.get(server_name),
                force_login=force_login,
            )
            definitions = connection.tools(scope)
            generation = self._publish_server(
                server_name, connection, definitions, scope
            )
        except Exception as error:
            if connection is not None:
                connection.close()
            with self._lock:
                if not scope.is_cancelled() or (
                    self._statuses[server_name]["status"] == "connecting"
                ):
                    self._statuses[server_name].update({
                        "status": "failed",
                        "tools": 0,
                        "error": str(error),
                    })
                self._condition.notify_all()
            log.warning(
                "MCP server unavailable name=%s: %s", server_name, error
            )
            return
        if generation is not None:
            try:
                self._catalog_ready(server_name, generation)
            except Exception as error:
                generation.record_error(str(error))
                log.warning(
                    "MCP catalog unavailable name=%s: %s", server_name, error
                )

    def _publish_server(self, server_name, connection, definitions, scope):
        generation = McpConnectionCatalog(connection, definitions)
        with self._lock:
            if self._closed.is_set() or scope.is_cancelled():
                close = True
            else:
                self._servers[server_name] = generation
                self._connections[server_name] = connection
                self._statuses[server_name].update({
                    "status": "connected",
                    "tools": len(definitions),
                    "server_info": connection.server_info,
                })
                close = False
            self._condition.notify_all()
        if close:
            connection.close()
            return None
        log.info(
            "MCP server connected name=%s tools=%d",
            server_name,
            len(definitions),
        )
        return generation

    def _retire_server(self, name):
        generation = self._servers.pop(name, None)
        if generation is not None:
            generation.retire()

    def server_statuses(self):
        with self._lock:
            self._retire_unavailable_servers()
            statuses = []
            for name in sorted(self._statuses):
                status = dict(self._statuses[name])
                server = self._servers.get(name)
                if server is not None:
                    error = server.error
                    if error is not None:
                        status["catalog_error"] = error
                statuses.append(status)
            return statuses

    def supports_browser_login(self, server_name):
        config = self._definitions.get(server_name)
        return (
            config is not None
            and config["enabled"]
            and config["type"] == "remote"
            and server_name not in self._subscription_auths
            and config.get("bearer_token_file") is None
            and not any(
                key.lower() == "authorization"
                for key in config.get("headers", {})
            )
        )

    def reconnect(self, server_name, *, cancel, force_login=False):
        with self._lock:
            config = self._definitions.get(server_name)
            if config is None or not config["enabled"]:
                message = f"unknown or disabled MCP server {server_name!r}"
                raise McpError(message)
            if force_login and not self.supports_browser_login(server_name):
                message = "browser login requires a managed HTTP OAuth server"
                raise McpError(message)
            if self._closed.is_set() or self._shutdown.is_beginning():
                message = "MCP client is closed"
                raise McpError(message)
            if server_name in self._reconnects:
                message = f"MCP server {server_name!r} is already reconnecting"
                raise McpError(message)
            scope = McpReconnectScope()
            self._reconnects[server_name] = scope
            starter = self._starters[server_name]
        retired = False
        try:
            with cancel.blocking_on(scope):
                scope.check()
                if not starter.wait_finished(0):
                    retired = True
                    starter.stop()
                    if not starter.wait_finished(
                        self._shutdown_timeout_seconds
                    ):
                        message = (
                            f"MCP server {server_name!r} startup did not stop; "
                            "no replacement was started"
                        )
                        raise TimeoutError(message)
                scope.check()
                with self._lock:
                    if self._closed.is_set() or self._shutdown.is_beginning():
                        message = "MCP client is closed"
                        raise McpError(message)
                    retired = True
                    previous = self._connections.pop(server_name, None)
                    self._retire_server(server_name)
                    self._statuses[server_name] = {
                        "name": server_name,
                        "type": config["type"],
                        "status": "connecting",
                        "tools": 0,
                    }
                    self._condition.notify_all()
                if previous is not None:
                    previous.close()
                scope.check()
                self._start_server(
                    server_name,
                    config,
                    self._workspace,
                    self._store,
                    scope,
                    force_login=force_login,
                )
                scope.check()
                with self._lock:
                    if self._closed.is_set() or self._shutdown.is_beginning():
                        message = "MCP client is closed"
                        raise McpError(message)
                    status = dict(self._statuses[server_name])
                if status["status"] != "connected":
                    message = status.get("error", "MCP reconnect failed")
                    raise McpError(message)
                return status
        except Exception as error:
            if retired:
                with self._lock:
                    failed_connection = self._connections.pop(server_name, None)
                    self._retire_server(server_name)
                    self._statuses[server_name].update(
                        status="failed", tools=0, error=str(error)
                    )
                    self._condition.notify_all()
                if failed_connection is not None:
                    with suppress(Exception):
                        failed_connection.close()
            raise
        finally:
            with self._lock:
                del self._reconnects[server_name]
                self._condition.notify_all()

    def catalog_for(self, server_name, timeout, cancel):
        operation = McpRequest(timeout, self._condition)
        with operation, cancel.blocking_on(operation), self._condition:
            while True:
                operation.remaining()
                if self._closed.is_set() or self._shutdown.is_beginning():
                    message = "MCP client is closed"
                    raise McpError(message)
                status = self._statuses.get(server_name)
                if status is None:
                    message = f"unknown MCP server {server_name!r}"
                    raise McpError(message)
                if status["status"] != "connecting":
                    break
                self._condition.wait(operation.remaining())
            self._retire_unavailable_servers()
            server = self._servers.get(server_name)
            if server is None:
                message = (
                    f"MCP server {server_name!r} is unavailable "
                    f"({status['status']}). No tool call was dispatched."
                )
                detail = status.get("error")
                if detail is not None:
                    message += f" Previous connection failure: {detail}"
                raise McpError(message)
            return server

    def catalog_if_connected(self, server_name):
        with self._lock:
            self._retire_unavailable_servers()
            return self._servers.get(server_name)

    def wait_until_ready(self, timeout):
        deadline = time.monotonic() + timeout
        with self._lock:
            starters = tuple(self._starters.items())
        pending = []
        for server, starter in starters:
            remaining = max(0, deadline - time.monotonic())
            if not starter.wait_finished(remaining):
                pending.append(server)
        if pending:
            names = ", ".join(pending)
            message = f"MCP startup did not finish within {timeout}s: {names}"
            raise TimeoutError(message)
        with self._condition:
            while self._reconnects:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    message = "MCP reconnect did not finish before the deadline"
                    raise TimeoutError(message)
                self._condition.wait(remaining)
        return self.server_statuses()

    def mcp_health_targets(self):
        statuses = {
            item["name"]: item["status"] for item in self.server_statuses()
        }
        with self._lock:
            servers = dict(self._servers)
        targets = []
        for name in sorted(statuses):
            status = statuses[name]
            connection = None
            if status == "connected" and name in servers:
                connection = servers[name].connection
            targets.append((name, status, connection))
        return tuple(targets)

    def _retire_unavailable_servers(self):
        for name, generation in tuple(self._servers.items()):
            error = generation.connection.availability_error()
            if error is not None:
                self._retire_server(name)
                self._statuses[name].update(
                    status="failed", tools=0, error=error
                )

    def close(self):
        self._closed.set()
        with self._condition:
            for name in tuple(self._servers):
                self._retire_server(name)
            starters = tuple(self._starters.values())
            reconnects = tuple(self._reconnects.values())
            self._condition.notify_all()
        for scope in reconnects:
            scope.cancel()
        for starter in starters:
            starter.stop()
        with self._lock:
            connections = list(self._connections.items())
            self._connections.clear()
        for name, connection in reversed(connections):
            with suppress(Exception), shutdown_step(f"MCP server {name}"):
                connection.close()


class McpReconnectScope(WorkScope):
    def __init__(self):
        super().__init__(lambda resource: resource.interrupt())

    def interrupt(self):
        self.cancel()

    def check(self):
        if self.is_cancelled():
            message = "MCP reconnect interrupted"
            raise McpError(message)


class CombinedToolClient(RefreshingToolClient):
    """Route requests through clients whose lifetimes are managed by owners."""

    def __init__(self, *clients, result_filter=None, directory=None):
        self._clients = tuple(
            client for client in clients if client is not None
        )
        self._result_filter = result_filter
        self._directory = (
            Path.cwd() if directory is None else Path(directory).absolute()
        )
        self._lock = threading.Lock()
        self._snapshot_clients = None
        self._snapshot_client = None

    def _snapshot(self, clients):
        try:
            return StaticToolClient(
                self._combined_entries(clients), self._directory
            )
        except ValueError as error:
            raise McpError(str(error)) from error

    def _combined_entries(self, clients):
        for client in clients:
            for entry in client.entries():
                definition = offered_tool_definition(
                    entry.definition,
                    result_filters=entry.tool.result_filter_allowed,
                )
                yield ToolEntry(
                    definition,
                    entry.tool,
                    result_filter=self._result_filter,
                    read_only=entry.read_only,
                )

    def snapshot(self):
        clients = tuple(client.snapshot() for client in self._clients)
        with self._lock:
            if clients != self._snapshot_clients:
                snapshot = self._snapshot(clients)
                self._snapshot_client = snapshot
                self._snapshot_clients = clients
            return self._snapshot_client

    def mcp_health_targets(self):
        targets = []
        for client in self._clients:
            targets.extend(client.mcp_health_targets())
        return tuple(targets)

    def wait_until_ready(self, timeout):
        deadline = time.monotonic() + timeout
        for client in self._clients:
            client.wait_until_ready(max(0, deadline - time.monotonic()))


def _mcp_status_tool():
    return {
        "type": "function",
        "name": "mcp_status",
        "description": (
            "Report whether each configured MCP server is disabled, "
            "connecting, connected, or failed, including discovered tool "
            "counts and startup errors."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
        "strict": True,
    }


def _connect(
    name,
    config,
    workspace,
    store,
    scope,
    shutdown,
    *,
    shutdown_timeout_seconds,
    oauth_config,
    protocol_version,
    subscription_auth=None,
    force_login=False,
):
    timeout = config["timeout_seconds"]
    if config["type"] == "local":
        cwd = config.get("cwd")
        cwd = Path(workspace) if cwd is None else Path(workspace) / cwd
        transport = StdioTransport(
            name,
            config["command"],
            cwd,
            config.get("environment", {}),
            shutdown,
            shutdown_timeout_seconds=shutdown_timeout_seconds,
        )
    else:
        headers = {**config.get("headers", {}), **_bearer_headers(config)}
        transport = StreamableHttpTransport(
            name,
            config["url"],
            headers,
            config.get("user_agent")
            or f"{MCP_CLIENT_NAME}/{version('clive')} (cli)",
            timeout,
            store,
            oauth_config=oauth_config,
            protocol_version=protocol_version,
            subscription_auth=subscription_auth,
            force_login=force_login,
        )
    try:
        return McpConnection(
            transport, timeout, scope, protocol_version=protocol_version
        )
    except BaseException:
        transport.close()
        raise


def _bearer_headers(config):
    token_file = config.get("bearer_token_file")
    if token_file is None:
        return {}
    try:
        text = Path(token_file).expanduser().read_text(encoding="utf-8")
        if config.get("bearer_token_json_path"):
            value = json.loads(text)
        else:
            value = text.strip()
        for name in config.get("bearer_token_json_path", ()):
            value = value[name]
    except (KeyError, OSError, TypeError, ValueError) as error:
        message = "could not read configured bearer token"
        raise McpError(message) from error
    if not isinstance(value, str) or not value:
        message = "configured bearer token must be a non-empty string"
        raise McpError(message)
    return {"Authorization": f"Bearer {value}"}


def _readable_citation(match):
    references = []
    for reference in match[1].split("\ue202"):
        fields = reference.split("\u2020")
        identifier = fields[0]
        if not identifier:
            return match[0]
        label = "; ".join(fields[1:])
        references.append(f"{identifier}: {label}" if label else identifier)
    return "[" + ", ".join(references) + "]"


def mcp_call_error(message):
    result = ToolResult.error(message)
    return result._replace(text_override=f"MCP tool error:\n{result.text}")


def mcp_result(result, image_store_directory=None):
    failed = result.get("isError") is True
    details = result.get("structuredContent")
    content = result.get("content", [])
    if not isinstance(content, list):
        text = json.dumps(result)
        summary = _remote_error_reason(text) if failed else None
        return ToolResult(text, failed=failed, failure_summary=summary)
    if any(
        isinstance(item, dict) and item.get("type") == "image"
        for item in content
    ):
        return _store_image_result(content, image_store_directory, failed)
    parts = []
    for item in content:
        if (
            isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ):
            # Decode API citation syntax before creating output artifacts;
            # command-output replay must preserve the stored bytes unchanged.
            parts.append(_OPENAI_CITATION.sub(_readable_citation, item["text"]))
        else:
            parts.append(json.dumps(item, separators=(",", ":")))
    if not parts and details is not None:
        parts.append(json.dumps(details))
    text = "\n".join(parts)
    summary = None
    if failed:
        summary = _remote_error_reason(text)
        text = "\n".join(("MCP tool error:", *parts))
    return ToolResult(
        text, failed=failed, details=details, failure_summary=summary
    )


def _store_image_result(content, image_store_directory, failed):
    if image_store_directory is None:
        message = "image storage is unavailable"
        raise McpError(message)
    entries = []
    images = []
    total_bytes = 0
    for item in content:
        if not isinstance(item, dict):
            message = "invalid image result content"
            raise McpError(message)
        if item.get("type") == "text" and isinstance(item.get("text"), str):
            entries.append({"type": "text", "text": item["text"]})
            continue
        if item.get("type") != "image":
            message = "unsupported image result content"
            raise McpError(message)
        if len(images) >= _MCP_IMAGE_MAX_COUNT:
            message = "too many images in MCP result"
            raise McpError(message)
        mime = item.get("mimeType")
        formats = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/webp": ".webp",
            "image/gif": ".gif",
        }
        if not isinstance(mime, str) or mime not in formats:
            message = "unsupported MCP image MIME type"
            raise McpError(message)
        data = item.get("data")
        if not isinstance(data, str) or not data:
            message = "MCP image has no base64 data"
            raise McpError(message)
        remaining = _MCP_IMAGE_MAX_BYTES - total_bytes
        if len(data) > (remaining + 2) // 3 * 4:
            message = "MCP image result is too large"
            raise McpError(message)
        try:
            image = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError) as error:
            message = "invalid MCP image base64"
            raise McpError(message) from error
        total_bytes += len(image)
        if total_bytes > _MCP_IMAGE_MAX_BYTES:
            message = "MCP image result is too large"
            raise McpError(message)
        if (
            (mime == "image/png" and not image.startswith(b"\x89PNG\r\n\x1a\n"))
            or (mime == "image/jpeg" and not image.startswith(b"\xff\xd8\xff"))
            or (mime == "image/gif" and not image.startswith(b"GIF8"))
            or (
                mime == "image/webp"
                and not (image.startswith(b"RIFF") and image[8:12] == b"WEBP")
            )
        ):
            message = "MCP image data does not match MIME type"
            raise McpError(message)
        images.append((len(entries), image, mime, formats[mime]))
        entries.append({"type": "image", "mime": mime})

    directory = Path(image_store_directory).absolute()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or stat.S_IMODE(directory.stat().st_mode) & 0o077:
        message = "MCP image directory must be private"
        raise McpError(message)
    saved = []
    try:
        for position, image, mime, suffix in images:
            path = directory / f"{uuid4().hex}{suffix}"
            descriptor = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
            )
            saved.append(path)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(image)
            entries[position] = {
                "type": "image",
                "image_path": str(path),
                "mime": mime,
            }
    except BaseException:
        for path in saved:
            path.unlink(missing_ok=True)
        raise
    display = []
    model = []
    for entry in entries:
        if entry["type"] == "image":
            display.append(f"Image saved: {entry['image_path']}")
            model.append({**entry, "type": "input_image"})
        else:
            text = entry["text"]
            display.append(text)
            model.append({"type": "input_text", "text": text})
    details = {"mcp_image_content": entries}
    if failed:
        details["isError"] = True
        return ToolResult.from_details(details, failed=True)
    return ToolResult(
        json.dumps(details),
        details=details,
        model_content=model,
        display_text="\n".join(display),
    )


def _sanitize(value):
    return _TOOL_CHARACTER.sub("_", value)


def _required_string(value, key):
    item = value.get(key)
    if not isinstance(item, str) or not item:
        message = f"OAuth response needs {key}"
        raise McpError(message)
    return item


def _first_string(value, key):
    items = value.get(key)
    if isinstance(items, list):
        return next((item for item in items if isinstance(item, str)), None)
    return None


def _scope(resource, authorization):
    for metadata in (resource, authorization):
        scopes = metadata.get("scopes_supported")
        if isinstance(scopes, list) and all(
            isinstance(item, str) for item in scopes
        ):
            return " ".join(scopes)
    return ""


def _first_json(urls, user_agent, operation):
    last_error = None
    for url in dict.fromkeys(urls):
        try:
            _validate_url(url)
            request = Request(url, headers={"User-Agent": user_agent})
            with operation.open(request) as response:
                value = json.load(response)
            if isinstance(value, dict):
                return value
        except (OSError, ValueError) as error:
            operation.remaining()
            last_error = error
    message = f"OAuth metadata discovery failed: {last_error}"
    raise McpError(message)


def _post_form_or_json(url, fields, user_agent, *, json_body=False, operation):
    _validate_url(url)
    if json_body:
        body = json.dumps(fields).encode("utf-8")
        content_type = "application/json"
    else:
        body = urlencode(fields).encode("ascii")
        content_type = "application/x-www-form-urlencoded"
    request = Request(
        url,
        data=body,
        headers={
            "Content-Type": content_type,
            "Accept": "application/json",
            "User-Agent": user_agent,
        },
        method="POST",
    )
    try:
        with operation.open(request) as response:
            value = json.load(response)
    except HTTPError as error:
        with error:
            detail = error.read().decode("utf-8", errors="replace")
        message = f"OAuth HTTP {error.code}: {detail}"
        raise McpError(message) from error
    if not isinstance(value, dict):
        message = "OAuth endpoint returned a non-object"
        raise McpError(message)
    return value


def _expires_at(token):
    expires_at = token.get("expires_at")
    return expires_at if isinstance(expires_at, int | float) else None


def _validate_url(url):
    parsed = urlsplit(url)
    if parsed.scheme == "https":
        return
    if parsed.scheme == "http" and parsed.hostname in LOOPBACK_HOSTS:
        return
    message = "MCP URL must use HTTPS or loopback HTTP"
    raise ValueError(message)
