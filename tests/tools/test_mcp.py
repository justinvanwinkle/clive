import json
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from importlib.metadata import version
from urllib.parse import parse_qs
from urllib.parse import urlencode
from urllib.parse import urlsplit
from urllib.request import urlopen

from clive.tools import mcp
from clive.tools.mcp import CombinedToolClient
from clive.tools.mcp import ExternalMcpClient
from clive.tools.mcp import McpAuthStore


def wait_for_tools(client, expected, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        names = [tool["name"] for tool in client.responses_tools()]
        if names == expected:
            return
        time.sleep(0.01)
    assert names == expected


def test_local_stdio_tools_are_namespaced_and_callable(tmp_path):
    server = tmp_path / "server.py"
    server.write_text(
        "import json, os, sys\n"
        "for line in sys.stdin:\n"
        " request = json.loads(line)\n"
        " if 'id' not in request: continue\n"
        " method = request['method']\n"
        " if method == 'initialize':\n"
        "  result = {'protocolVersion': '2025-06-18', "
        "'capabilities': {'tools': {}}, 'serverInfo': {'name': 'fake', "
        "'version': '1'}}\n"
        " elif method == 'tools/list':\n"
        "  result = {'tools': [{'name': 'say.hi', "
        "'description': 'say hello', 'inputSchema': {'type': 'object'}}]}\n"
        " else:\n"
        "  result = {'content': [{'type': 'text', "
        "'text': os.environ['GREETING']}]}\n"
        " print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], "
        "'result': result}), flush=True)\n"
    )
    client = ExternalMcpClient(
        {
            "my.server": {
                "type": "local",
                "enabled": True,
                "timeout_seconds": 2,
                "command": [sys.executable, str(server)],
                "environment": {"GREETING": "hello"},
            }
        },
        tmp_path,
        McpAuthStore(tmp_path / "auth.json"),
    )
    try:
        wait_for_tools(client, ["mcp_status", "my_server_say_hi"], 2)
        assert client.call("my_server_say_hi", "{}") == "hello"
        status = json.loads(client.call("mcp_status", "{}"))
        assert status["servers"][0]["status"] == "connected"
        assert status["servers"][0]["tools"] == 1
    finally:
        client.close()


def test_streamable_http_uses_headers_session_and_sse(tmp_path):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(
                self.rfile.read(int(self.headers["Content-Length"]))
            )
            received.append((request, dict(self.headers)))
            method = request["method"]
            if "id" not in request:
                self.send_response(202)
                self.end_headers()
                return
            if method == "initialize":
                result = {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "remote", "version": "1"},
                }
            elif method == "tools/list":
                result = {
                    "tools": [
                        {"name": "lookup", "inputSchema": {"type": "object"}}
                    ]
                }
            else:
                result = {"content": [{"type": "text", "text": "found"}]}
            payload = json.dumps({
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": result,
            })
            body = f"data: {payload}\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            if method == "initialize":
                self.send_header("Mcp-Session-Id", "session-1")
            self.end_headers()
            self.wfile.write(body)

        def do_DELETE(self):
            received.append(("delete", dict(self.headers)))
            self.send_response(204)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/mcp"
    client = ExternalMcpClient(
        {
            "docs": {
                "type": "remote",
                "enabled": True,
                "timeout_seconds": 2,
                "url": url,
                "headers": {"X-Test": "yes"},
                "user_agent": "custom-mcp-client/1",
            }
        },
        tmp_path,
        McpAuthStore(tmp_path / "auth.json"),
    )
    try:
        wait_for_tools(client, ["mcp_status", "docs_lookup"], 2)
        assert client.call("docs_lookup", "{}") == "found"
    finally:
        client.close()
        server.shutdown()
        thread.join()
        server.server_close()
    headers = [
        {key.lower(): value for key, value in item[1].items()}
        for item in received
        if isinstance(item[0], dict)
    ]
    assert all(item["x-test"] == "yes" for item in headers)
    assert all(item["user-agent"] == "custom-mcp-client/1" for item in headers)
    assert headers[-1]["mcp-session-id"] == "session-1"
    delete = next(item for item in received if item[0] == "delete")
    assert {key.lower(): value for key, value in delete[1].items()}[
        "mcp-session-id"
    ] == "session-1"


def test_auth_store_is_private_and_bound_to_exact_url(tmp_path):
    path = tmp_path / "data" / "mcp-auth.json"
    store = McpAuthStore(path)
    store.set("docs", "https://one.test/mcp", {"token": {"access": "x"}})

    assert store.get("docs", "https://one.test/mcp")["token"] == {"access": "x"}
    assert store.get("docs", "https://two.test/mcp") == {}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_streamable_http_completes_oauth_pkce_and_persists_tokens(
    tmp_path, monkeypatch
):
    mcp_authorizations = []
    tokens = []
    registrations = []
    user_agents = []
    endpoint = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            user_agents.append(self.headers.get("User-Agent"))
            if self.path.startswith("/.well-known/oauth-protected-resource"):
                self._json({
                    "authorization_servers": [endpoint["origin"]],
                    "scopes_supported": ["mcp:tools"],
                })
                return
            if self.path == "/.well-known/oauth-authorization-server":
                self._json({
                    "authorization_endpoint": endpoint["origin"] + "/authorize",
                    "token_endpoint": endpoint["origin"] + "/token",
                    "registration_endpoint": endpoint["origin"] + "/register",
                })
                return
            self.send_error(404)

        def do_POST(self):
            user_agents.append(self.headers.get("User-Agent"))
            length = int(self.headers["Content-Length"])
            body = self.rfile.read(length)
            if self.path == "/register":
                registrations.append(json.loads(body))
                self._json({"client_id": "dynamic-client"})
                return
            if self.path == "/token":
                tokens.append(parse_qs(body.decode()))
                self._json({
                    "access_token": "access-token",
                    "refresh_token": "refresh-token",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                })
                return
            authorization = self.headers.get("Authorization")
            mcp_authorizations.append(authorization)
            if authorization != "Bearer access-token":
                self.send_response(401)
                self.send_header(
                    "WWW-Authenticate",
                    'Bearer resource_metadata="'
                    + endpoint["origin"]
                    + '/.well-known/oauth-protected-resource"',
                )
                self.end_headers()
                return
            request = json.loads(body)
            if "id" not in request:
                self.send_response(202)
                self.end_headers()
                return
            if request["method"] == "initialize":
                result = {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "oauth", "version": "1"},
                }
            else:
                result = {"tools": []}
            self._json({
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": result,
            })

        def _json(self, value):
            body = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    endpoint["origin"] = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever)
    thread.start()

    def authorize(url):
        parameters = parse_qs(urlsplit(url).query)

        def callback():
            query = urlencode({
                "code": "authorization-code",
                "state": parameters["state"][0],
            })
            redirect_uri = parameters["redirect_uri"][0]
            redirect = urlsplit(redirect_uri)
            assert redirect.scheme == "http"
            assert redirect.hostname == "127.0.0.1"
            with urlopen(  # noqa: S310 -- asserted loopback callback.
                f"{redirect_uri}?{query}"
            ):
                pass

        threading.Thread(target=callback).start()
        return True

    monkeypatch.setattr(mcp.webbrowser, "open", authorize)
    auth_path = tmp_path / "mcp-auth.json"
    client = ExternalMcpClient(
        {
            "secure": {
                "type": "remote",
                "enabled": True,
                "timeout_seconds": 2,
                "url": endpoint["origin"] + "/mcp",
            }
        },
        tmp_path,
        McpAuthStore(auth_path),
    )
    try:
        deadline = time.monotonic() + 2
        while not auth_path.is_file() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert auth_path.is_file()
        assert [tool["name"] for tool in client.responses_tools()] == [
            "mcp_status"
        ]
    finally:
        client.close()
        server.shutdown()
        thread.join()
        server.server_close()

    assert registrations[0]["token_endpoint_auth_method"] == "none"
    assert tokens[0]["code_verifier"][0]
    assert tokens[0]["resource"] == [endpoint["origin"] + "/mcp"]
    assert mcp_authorizations[0] is None
    assert set(mcp_authorizations[1:]) == {"Bearer access-token"}
    saved = json.loads(auth_path.read_text())["secure"]
    assert saved["token"]["refresh_token"] == "refresh-token"
    assert set(user_agents) == {f"clive/{version('clive')} (cli)"}


def test_external_servers_start_without_blocking_the_caller(
    tmp_path, monkeypatch
):
    started = threading.Event()
    release = threading.Event()

    class Connection:
        def tools(self):
            return [{"name": "ready", "inputSchema": {"type": "object"}}]

        def call(self, name, arguments):
            return {"content": [{"type": "text", "text": name}]}

        def close(self):
            pass

    def connect(_name, _config, _workspace, _store):
        started.set()
        release.wait(2)
        return Connection()

    monkeypatch.setattr(mcp, "_connect", connect)
    before = time.monotonic()
    client = ExternalMcpClient(
        {
            "slow": {
                "type": "remote",
                "enabled": True,
                "timeout_seconds": 2,
                "url": "https://example.test/mcp",
            }
        },
        tmp_path,
        McpAuthStore(tmp_path / "auth.json"),
    )
    try:
        assert time.monotonic() - before < 0.5
        assert started.wait(0.5)
        assert [tool["name"] for tool in client.responses_tools()] == [
            "mcp_status"
        ]
        status = json.loads(client.call("mcp_status", "{}"))
        assert status["servers"] == [{
            "name": "slow",
            "type": "remote",
            "status": "connecting",
            "tools": 0,
        }]
        release.set()
        wait_for_tools(client, ["mcp_status", "slow_ready"], 1)
    finally:
        release.set()
        client.close()


def test_combined_client_keeps_builtin_and_external_routes():
    class Client:
        def __init__(self, name):
            self.name = name

        def responses_tools(self):
            return [{"name": self.name}]

        def call(self, name, arguments_text, cancel=None):
            return f"{name}:{arguments_text}"

    combined = CombinedToolClient(Client("fs"), Client("docs_lookup"))

    assert [item["name"] for item in combined.responses_tools()] == [
        "fs",
        "docs_lookup",
    ]
    assert combined.call("docs_lookup", "{}") == "docs_lookup:{}"


def test_mcp_status_reports_disabled_and_failed_servers(
    tmp_path, monkeypatch
):
    def fail(_name, _config, _workspace, _store):
        message = "connection refused"
        raise RuntimeError(message)

    monkeypatch.setattr(mcp, "_connect", fail)
    client = ExternalMcpClient(
        {
            "disabled": {"type": "remote", "enabled": False},
            "failed": {
                "type": "remote",
                "enabled": True,
                "timeout_seconds": 1,
                "url": "https://example.test/mcp",
            },
        },
        tmp_path,
        McpAuthStore(tmp_path / "auth.json"),
    )
    try:
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            result = json.loads(client.call("mcp_status", "{}"))
            if result["servers"][1]["status"] == "failed":
                break
            time.sleep(0.01)
        assert result == {
            "servers": [
                {
                    "name": "disabled",
                    "type": "remote",
                    "status": "disabled",
                    "tools": 0,
                },
                {
                    "name": "failed",
                    "type": "remote",
                    "status": "failed",
                    "tools": 0,
                    "error": "connection refused",
                },
            ]
        }
        error = json.loads(client.call("mcp_status", '{"extra": true}'))
        assert error == {"error": "arguments must be an empty object"}
    finally:
        client.close()
