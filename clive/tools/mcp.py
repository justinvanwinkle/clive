"""External MCP clients for stdio and Streamable HTTP servers."""

import base64
import hashlib
import json
import logging
import os
import queue
import re
import secrets
import subprocess
import threading
import time
import webbrowser
from contextlib import suppress
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from importlib.metadata import version
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs
from urllib.parse import urlencode
from urllib.parse import urlsplit
from urllib.request import Request
from urllib.request import urlopen

from clive.constants import LOOPBACK_HOSTS
from clive.constants import MCP_AUTH_FILENAME
from clive.constants import MCP_CLIENT_NAME
from clive.constants import MCP_PROTOCOL_VERSION
from clive.providers.http import iter_server_sent_events

log = logging.getLogger(__name__)

_RESOURCE_METADATA = re.compile(r'resource_metadata="([^"]+)"')
_TOOL_CHARACTER = re.compile(r"[^A-Za-z0-9_-]")


class McpError(RuntimeError):
    pass


def _raise_mcp(message):
    raise McpError(message)


class McpAuthStore:
    """Own persistent OAuth credentials for configured MCP servers."""

    def __init__(self, path=None):
        self._path = self.default_path() if path is None else Path(path)
        self._lock = threading.Lock()

    @staticmethod
    def default_path():
        data_home = os.environ.get("XDG_DATA_HOME")
        root = (
            Path(data_home)
            if data_home and Path(data_home).is_absolute()
            else Path.home() / ".local" / "share"
        )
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
            self._write(values)

    def _read(self):
        try:
            value = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError, ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def _write(self, value):
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self._path.parent, 0o700)
        temporary = self._path.with_name(
            f".{self._path.name}.{secrets.token_hex(8)}"
        )
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(value, file)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self._path)
        finally:
            temporary.unlink(missing_ok=True)


class _Callback:
    def __init__(self, timeout_seconds):
        self._result = {}
        result = self._result

        class Handler(BaseHTTPRequestHandler):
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
        self._server.timeout = min(1, timeout_seconds)
        self._timeout_seconds = timeout_seconds

    @property
    def redirect_uri(self):
        return f"http://127.0.0.1:{self._server.server_port}/mcp/oauth/callback"

    def wait(self, state):
        deadline = time.monotonic() + self._timeout_seconds
        try:
            while not self._result and time.monotonic() < deadline:
                self._server.timeout = min(1, deadline - time.monotonic())
                self._server.handle_request()
        finally:
            self._server.server_close()
        if self._result.get("state") != state:
            _raise_mcp("invalid OAuth state")
        if "error" in self._result:
            _raise_mcp(
                self._result.get("error_description", self._result["error"])
            )
        code = self._result.get("code")
        if not code:
            message = "MCP OAuth callback timed out"
            raise TimeoutError(message)
        return code


class McpOAuth:
    def __init__(self, name, url, user_agent, timeout_seconds, store):
        self._name = name
        self._url = url
        self._user_agent = user_agent
        self._timeout = timeout_seconds
        self._store = store

    def authorization(self):
        saved = self._store.get(self._name, self._url)
        token = saved.get("token")
        if not isinstance(token, dict):
            return None
        expires_at = token.get("expires_at")
        if (
            isinstance(expires_at, int | float)
            and expires_at <= time.time() + 30
            and isinstance(token.get("refresh_token"), str)
        ):
            token = self._refresh(saved)
        access_token = token.get("access_token")
        return (
            f"Bearer {access_token}" if isinstance(access_token, str) else None
        )

    def authenticate(self, challenge):
        resource_metadata = self._resource_metadata(challenge)
        authorization_server = _first_string(
            resource_metadata, "authorization_servers"
        )
        if authorization_server is None:
            _raise_mcp("OAuth metadata has no authorization server")
        metadata = self._authorization_metadata(authorization_server)
        callback = _Callback(self._timeout)
        saved = self._store.get(self._name, self._url)
        client = saved.get("client")
        if not isinstance(client, dict) or not isinstance(
            client.get("client_id"), str
        ):
            client = self._register(metadata, callback.redirect_uri)
        verifier = secrets.token_urlsafe(64)
        challenge_value = _base64_url(
            hashlib.sha256(verifier.encode("ascii")).digest()
        )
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
        )
        self._store.set(
            self._name,
            self._url,
            {"client": client, "metadata": metadata, "token": token},
        )
        return f"Bearer {token['access_token']}"

    def _resource_metadata(self, challenge):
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
        return _first_json(candidates, self._user_agent, self._timeout)

    def _authorization_metadata(self, issuer):
        parsed = urlsplit(issuer)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        candidates = [
            f"{origin}/.well-known/oauth-authorization-server{parsed.path}",
            f"{issuer.rstrip('/')}/.well-known/openid-configuration",
        ]
        return _first_json(candidates, self._user_agent, self._timeout)

    def _register(self, metadata, redirect_uri):
        endpoint = metadata.get("registration_endpoint")
        if not isinstance(endpoint, str):
            _raise_mcp(
                "authorization server does not support dynamic registration"
            )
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
            self._timeout,
            json_body=True,
        )

    def _token_request(self, metadata, client, fields):
        fields["client_id"] = client["client_id"]
        if isinstance(client.get("client_secret"), str):
            fields["client_secret"] = client["client_secret"]
        response = _post_form_or_json(
            _required_string(metadata, "token_endpoint"),
            fields,
            self._user_agent,
            self._timeout,
        )
        access_token = _required_string(response, "access_token")
        result = {**response, "access_token": access_token}
        expires_in = result.get("expires_in")
        if isinstance(expires_in, int | float):
            result["expires_at"] = time.time() + expires_in
        return result

    def _refresh(self, saved):
        token = saved["token"]
        refreshed = self._token_request(
            saved["metadata"],
            saved["client"],
            {
                "grant_type": "refresh_token",
                "refresh_token": token["refresh_token"],
                "resource": self._url,
            },
        )
        if "refresh_token" not in refreshed:
            refreshed["refresh_token"] = token["refresh_token"]
        self._store.set(self._name, self._url, {**saved, "token": refreshed})
        return refreshed


class StdioTransport:
    def __init__(self, command, cwd, environment, timeout_seconds):
        process_environment = {**os.environ, **environment}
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
        self._timeout = timeout_seconds
        self._responses = queue.Queue()
        self._reader = threading.Thread(
            target=self._read, name="mcp-stdio-reader", daemon=True
        )
        self._errors = threading.Thread(
            target=self._read_errors, name="mcp-stderr-reader", daemon=True
        )
        self._reader.start()
        self._errors.start()

    def request(self, payload):
        if self._process.poll() is not None:
            _raise_mcp(f"MCP process exited with {self._process.returncode}")
        assert self._process.stdin is not None
        self._process.stdin.write(json.dumps(payload, separators=(",", ":")))
        self._process.stdin.write("\n")
        self._process.stdin.flush()
        if "id" not in payload:
            return None
        deadline = time.monotonic() + self._timeout
        while True:
            try:
                response = self._responses.get(
                    timeout=max(0, deadline - time.monotonic())
                )
            except queue.Empty as error:
                message = "MCP stdio request timed out"
                raise TimeoutError(message) from error
            if response.get("id") == payload["id"]:
                return response

    def close(self):
        if self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=self._timeout)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
        for stream in (
            self._process.stdin,
            self._process.stdout,
            self._process.stderr,
        ):
            if stream is not None:
                stream.close()

    def _read(self):
        assert self._process.stdout is not None
        for line in self._process.stdout:
            try:
                value = json.loads(line)
            except ValueError:
                log.warning("discarding invalid MCP stdio message")
                continue
            if isinstance(value, dict) and "id" in value:
                self._responses.put(value)

    def _read_errors(self):
        assert self._process.stderr is not None
        for line in self._process.stderr:
            log.info("MCP stderr: %s", line.rstrip())


class StreamableHttpTransport:
    def __init__(
        self, name, url, headers, user_agent, timeout_seconds, auth_store
    ):
        _validate_url(url)
        self._url = url
        header_user_agent = next(
            (
                value
                for key, value in headers.items()
                if key.lower() == "user-agent"
            ),
            None,
        )
        self._headers = {
            key: value
            for key, value in headers.items()
            if key.lower() != "user-agent"
        }
        self._user_agent = user_agent or header_user_agent
        self._timeout = timeout_seconds
        self._session_id = None
        self._oauth = McpOAuth(
            name, url, self._user_agent, timeout_seconds, auth_store
        )

    def request(self, payload):
        authorization = self._oauth.authorization()
        try:
            return self._post(payload, authorization)
        except _Unauthorized as error:
            authorization = self._oauth.authenticate(error.challenge)
            return self._post(payload, authorization)

    def close(self):
        if self._session_id is None:
            return
        headers = self._request_headers(self._oauth.authorization())
        request = Request(  # noqa: S310 -- URL validated at construction.
            self._url, headers=headers, method="DELETE"
        )
        with suppress(OSError, HTTPError):
            with urlopen(request, timeout=self._timeout):  # noqa: S310
                pass

    def _post(self, payload, authorization):
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = self._request_headers(authorization)
        request = Request(  # noqa: S310 -- URL validated at construction.
            self._url, data=body, headers=headers, method="POST"
        )
        try:
            response = urlopen(request, timeout=self._timeout)  # noqa: S310
        except HTTPError as error:
            if error.code == 401:
                raise _Unauthorized(
                    error.headers.get("WWW-Authenticate", "")
                ) from error
            with error:
                detail = error.read().decode("utf-8", errors="replace")
            _raise_mcp(f"HTTP {error.code}: {detail}")
        with response:
            session_id = response.headers.get("Mcp-Session-Id")
            if session_id:
                self._session_id = session_id
            if "id" not in payload:
                return None
            content_type = response.headers.get_content_type()
            if content_type == "text/event-stream":
                for item in iter_server_sent_events(response):
                    if item.get("id") == payload["id"]:
                        return item
                _raise_mcp("MCP stream ended without a response")
            value = json.load(response)
        if not isinstance(value, dict):
            _raise_mcp("MCP response must be an object")
        return value

    def _request_headers(self, authorization):
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
            "User-Agent": self._user_agent,
            **self._headers,
        }
        if self._session_id is not None:
            headers["Mcp-Session-Id"] = self._session_id
        if authorization is not None:
            headers["Authorization"] = authorization
        return headers


class _Unauthorized(Exception):
    def __init__(self, challenge):
        self.challenge = challenge


class McpConnection:
    def __init__(self, transport):
        self._transport = transport
        self._next_id = 0
        self._lock = threading.Lock()
        result = self.request(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {
                    "name": MCP_CLIENT_NAME,
                    "version": version("clive"),
                },
            },
        )
        self.server_info = result.get("serverInfo", {})
        self._transport.request({
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
        })

    def request(self, method, params):
        with self._lock:
            self._next_id += 1
            response = self._transport.request({
                "jsonrpc": "2.0",
                "id": self._next_id,
                "method": method,
                "params": params,
            })
        if not isinstance(response, dict):
            _raise_mcp("MCP request received no response")
        if "error" in response:
            error = response["error"]
            _raise_mcp(
                error.get("message", str(error))
                if isinstance(error, dict)
                else str(error)
            )
        result = response.get("result")
        if not isinstance(result, dict):
            _raise_mcp("MCP result must be an object")
        return result

    def tools(self):
        tools = []
        cursor = None
        seen = set()
        while True:
            params = {} if cursor is None else {"cursor": cursor}
            result = self.request("tools/list", params)
            page = result.get("tools")
            if not isinstance(page, list):
                _raise_mcp("tools/list result must contain an array")
            tools.extend(page)
            cursor = result.get("nextCursor")
            if cursor is None:
                return tools
            if not isinstance(cursor, str) or cursor in seen:
                _raise_mcp("tools/list returned an invalid cursor")
            seen.add(cursor)

    def call(self, name, arguments):
        return self.request(
            "tools/call", {"name": name, "arguments": arguments}
        )

    def close(self):
        self._transport.close()


class ExternalMcpClient:
    """Merge configured MCP server tools behind Clive's tool-client API."""

    def __init__(self, definitions, workspace, auth_store=None):
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._connections = []
        self._servers = {}
        self._statuses = {
            name: {
                "name": name,
                "type": config["type"],
                "status": "connecting" if config["enabled"] else "disabled",
                "tools": 0,
            }
            for name, config in sorted(definitions.items())
        }
        self._threads = []
        store = McpAuthStore() if auth_store is None else auth_store
        for server_name in sorted(definitions):
            config = definitions[server_name]
            if not config["enabled"]:
                continue
            thread = threading.Thread(
                target=self._start_server,
                args=(server_name, config, workspace, store),
                name=f"mcp-start-{_sanitize(server_name)}",
                daemon=True,
            )
            self._threads.append(thread)
            thread.start()

    def _start_server(self, server_name, config, workspace, store):
        connection = None
        try:
            connection = _connect(server_name, config, workspace, store)
            tools = self._prepare_tools(server_name, connection.tools())
        except Exception as error:
            if connection is not None:
                connection.close()
            with self._lock:
                self._statuses[server_name].update({
                    "status": "failed",
                    "error": str(error),
                })
            log.warning(
                "MCP server unavailable name=%s: %s", server_name, error
            )
            return
        with self._lock:
            if self._closed.is_set():
                close = True
            else:
                self._servers[server_name] = (connection, tools)
                self._connections.append(connection)
                self._statuses[server_name].update({
                    "status": "connected",
                    "tools": len(tools),
                    "server_info": getattr(connection, "server_info", {}),
                })
                close = False
        if close:
            connection.close()
            return
        log.info(
            "MCP server connected name=%s tools=%d", server_name, len(tools)
        )

    def _prepare_tools(self, server_name, tools):
        additions = []
        for tool in tools:
            if not isinstance(tool, dict) or not isinstance(
                tool.get("name"), str
            ):
                _raise_mcp("MCP tool needs a string name")
            exposed = f"{_sanitize(server_name)}_{_sanitize(tool['name'])}"
            if any(item[0] == exposed for item in additions):
                _raise_mcp(f"duplicate MCP tool name {exposed!r}")
            schema = tool.get("inputSchema", {"type": "object"})
            if not isinstance(schema, dict):
                _raise_mcp("MCP tool inputSchema must be an object")
            definition = {
                "type": "function",
                "name": exposed,
                "description": tool.get("description", ""),
                "parameters": schema,
                "strict": False,
            }
            additions.append((exposed, tool["name"], definition))
        return additions

    def responses_tools(self):
        return [
            _mcp_status_tool(),
            *[item[2] for item in self._snapshot_routes().values()],
        ]

    def _snapshot_routes(self):
        with self._lock:
            servers = dict(self._servers)
        routes = {}
        for server_name in sorted(servers):
            connection, additions = servers[server_name]
            names = {item[0] for item in additions}
            collisions = names & routes.keys()
            if collisions:
                log.warning(
                    "MCP server tools collide name=%s tools=%s",
                    server_name,
                    ",".join(sorted(collisions)),
                )
                continue
            for exposed, original, definition in additions:
                routes[exposed] = (connection, original, definition)
        return routes

    def call(self, name, arguments_text, cancel=None):
        if cancel is not None and cancel.is_cancelled:
            return "tool call interrupted"
        if name == "mcp_status":
            try:
                arguments = json.loads(arguments_text)
            except ValueError as error:
                return json.dumps({
                    "error": f"arguments are not valid JSON: {error}"
                })
            if arguments != {}:
                return json.dumps({
                    "error": "arguments must be an empty object"
                })
            with self._lock:
                statuses = [
                    dict(self._statuses[server_name])
                    for server_name in sorted(self._statuses)
                ]
            return json.dumps({"servers": statuses})
        route = self._snapshot_routes().get(name)
        if route is None:
            return json.dumps({"error": f"unknown tool {name!r}"})
        try:
            arguments = json.loads(arguments_text)
        except ValueError as error:
            return json.dumps({
                "error": f"arguments are not valid JSON: {error}"
            })
        if not isinstance(arguments, dict):
            return json.dumps({"error": "arguments must be an object"})
        try:
            result = route[0].call(route[1], arguments)
        except Exception as error:
            return json.dumps({"error": f"MCP tool failed: {error}"})
        return _tool_result_text(result)

    def close(self):
        self._closed.set()
        with self._lock:
            connections = list(self._connections)
            self._connections.clear()
            self._servers.clear()
        for connection in reversed(connections):
            with suppress(Exception):
                connection.close()


class CombinedToolClient:
    def __init__(self, *clients):
        self._clients = tuple(
            client for client in clients if client is not None
        )

    def _snapshot(self):
        routes = {}
        tools = []
        for client in self._clients:
            for tool in client.responses_tools():
                name = tool["name"]
                if name in routes:
                    _raise_mcp(f"duplicate tool name {name!r}")
                routes[name] = client
                tools.append(tool)
        return routes, tools

    def responses_tools(self):
        return self._snapshot()[1]

    def call(self, name, arguments_text, cancel=None):
        client = self._snapshot()[0].get(name)
        if client is None:
            return json.dumps({"error": f"unknown tool {name!r}"})
        return client.call(name, arguments_text, cancel=cancel)

    def close(self):
        for client in reversed(self._clients):
            close = getattr(client, "close", None)
            if close is not None:
                close()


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


def _connect(name, config, workspace, store):
    timeout = config["timeout_seconds"]
    if config["type"] == "local":
        cwd = config.get("cwd")
        cwd = Path(workspace) if cwd is None else Path(workspace) / cwd
        transport = StdioTransport(
            config["command"], cwd, config.get("environment", {}), timeout
        )
    else:
        transport = StreamableHttpTransport(
            name,
            config["url"],
            config.get("headers", {}),
            config.get("user_agent")
            or f"{MCP_CLIENT_NAME}/{version('clive')} (cli)",
            timeout,
            store,
        )
    try:
        return McpConnection(transport)
    except BaseException:
        transport.close()
        raise


def _tool_result_text(result):
    content = result.get("content", [])
    if not isinstance(content, list):
        return json.dumps(result)
    parts = []
    for item in content:
        if (
            isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ):
            parts.append(item["text"])
        else:
            parts.append(json.dumps(item, separators=(",", ":")))
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"]))
    if result.get("isError"):
        parts.insert(0, "MCP tool error:")
    return "\n".join(parts)


def _sanitize(value):
    return _TOOL_CHARACTER.sub("_", value)


def _base64_url(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _required_string(value, key):
    item = value.get(key)
    if not isinstance(item, str) or not item:
        _raise_mcp(f"OAuth response needs {key}")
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


def _first_json(urls, user_agent, timeout):
    last_error = None
    for url in dict.fromkeys(urls):
        try:
            _validate_url(url)
            request = Request(  # noqa: S310 -- URL validated above.
                url, headers={"User-Agent": user_agent}
            )
            with urlopen(request, timeout=timeout) as response:  # noqa: S310
                value = json.load(response)
            if isinstance(value, dict):
                return value
        except (OSError, ValueError) as error:
            last_error = error
    return _raise_mcp(f"OAuth metadata discovery failed: {last_error}")


def _post_form_or_json(url, fields, user_agent, timeout, *, json_body=False):
    _validate_url(url)
    if json_body:
        body = json.dumps(fields).encode("utf-8")
        content_type = "application/json"
    else:
        body = urlencode(fields).encode("ascii")
        content_type = "application/x-www-form-urlencoded"
    request = Request(  # noqa: S310 -- URL validated above.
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
        with urlopen(request, timeout=timeout) as response:  # noqa: S310
            value = json.load(response)
    except HTTPError as error:
        with error:
            detail = error.read().decode("utf-8", errors="replace")
        _raise_mcp(f"OAuth HTTP {error.code}: {detail}")
    if not isinstance(value, dict):
        _raise_mcp("OAuth endpoint returned a non-object")
    return value


def _validate_url(url):
    parsed = urlsplit(url)
    if parsed.scheme == "https":
        return
    if parsed.scheme == "http" and parsed.hostname in LOOPBACK_HOSTS:
        return
    message = "MCP URL must use HTTPS or loopback HTTP"
    raise ValueError(message)
