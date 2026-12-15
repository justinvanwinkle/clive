import base64
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from importlib.metadata import version
from typing import override
from urllib.parse import parse_qs
from urllib.parse import urlencode
from urllib.parse import urlsplit
from urllib.request import urlopen

import pytest

from clive.auth import NotAuthenticated
from clive.providers.codex_auth import Credentials
from clive.tools import mcp
from clive.tools.catalog import ToolCatalog
from clive.tools.mcp import CombinedToolClient
from clive.tools.mcp import McpAuthStore
from clive.tools.mcp import McpStatusTool
from clive.tools.mcp_service import McpCallTool
from clive.tools.result import ToolResult
from clive.tools.server import JsonQueryTool
from clive.tools.server import RipgrepTool
from clive.tools.tool import AICallableTool
from clive.tools.tool import prepare_tool_result
from clive.worker_thread import Shutdown
from tests.mcp_support import live_arguments
from tests.mcp_support import mcp_arguments
from tests.mcp_support import mcp_service
from tests.mcp_support import ResponseService
from tests.tool_server import run_tool
from tests.tool_server import TestToolClient


def expected_arguments():
    return {"expect": {"expected_lines": 1000}}


def remote(url, **settings):
    return {"type": "remote", "enabled": True, "url": url, **settings}


def local_server(*arguments, timeout=2, **settings):
    return {
        "type": "local",
        "enabled": True,
        "timeout_seconds": timeout,
        "command": [sys.executable, *map(str, arguments)],
        **settings,
    }


def start_client(
    tmp_path, definitions, *, shutdown=None, auth_path=None, **options
):
    return mcp_service(
        definitions,
        tmp_path,
        McpAuthStore(auth_path or tmp_path / "auth.json"),
        shutdown=shutdown if shutdown is not None else Shutdown(),
        shutdown_timeout_seconds=1,
        oauth_config=oauth_config(),
        **options,
    )


def call_live(client, server, operation):
    return run_tool(
        client,
        "mcp_call",
        live_arguments(client, server, operation, **expected_arguments()),
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "See \ue200cite\ue20214\u2020the documentation\ue201.",
            "See [14: the documentation].",
        ),
        (
            "\ue200cite\ue20254\u2020https://example.test\u2020example.test\ue201",
            "[54: https://example.test; example.test]",
        ),
        (
            "\ue200cite\ue202turn0search0\ue202turn1search2\ue201",
            "[turn0search0, turn1search2]",
        ),
        (
            (
                "\u201cSearch \u2192 Limit\u201d "
                "\ue200cite\ue20255\u2020Search \u2192 Limit\ue201"
            ),
            "\u201cSearch \u2192 Limit\u201d [55: Search \u2192 Limit]",
        ),
        ("unfinished \ue200cite\ue20214", "unfinished \ue200cite\ue20214"),
        ("\ue200other\ue20214\ue201", "\ue200other\ue20214\ue201"),
        ("plain \u00e9 text", "plain \u00e9 text"),
    ],
)
def test_mcp_text_citations_preserve_references_and_unicode(text, expected):
    class Connection:
        def call(self, _name, _arguments, cancel):
            return {"content": [{"type": "text", "text": text}]}

    client = ToolCatalog([McpCallTool(ResponseService(Connection()))])

    assert (
        run_tool(
            client,
            "mcp_call",
            mcp_arguments(
                "remote", "web.run", "revision", **expected_arguments()
            ),
        ).text
        == expected
    )


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"structuredContent": {"error": "domain data"}},
            '{"error": "domain data"}',
        ),
        (
            {"content": [{"type": "text", "text": "MCP tool error: example"}]},
            "MCP tool error: example",
        ),
    ],
)
@pytest.mark.parametrize("is_error", [False, True])
def test_mcp_result_status_comes_from_protocol(payload, expected, is_error):
    class Connection:
        def call(self, _name, _arguments, cancel):
            del cancel
            if is_error:
                return {**payload, "isError": True}
            return payload

    class ResultFilter:
        def apply(self, result, name, text, cancel=None, *, cwd=None):
            del cancel
            assert result.text == expected
            assert (name, text) == ("ripgrep_filter", "data")
            return ToolResult("filtered")

    tool = McpCallTool(ResponseService(Connection()))
    catalog = ToolCatalog([tool])
    combined = CombinedToolClient(catalog, result_filter=ResultFilter())
    raw = run_tool(
        combined,
        "mcp_call",
        mcp_arguments("remote", "lookup", "revision", **expected_arguments()),
    )
    assert raw.failed is is_error
    assert raw._replace(text_override=raw.text).failed is is_error
    presentation, _ = prepare_tool_result(tool, {}, raw, compact=True)
    assert (presentation.kind == "error") is is_error

    filtered = run_tool(
        combined,
        "mcp_call",
        mcp_arguments(
            "remote",
            "lookup",
            "revision",
            expect={"expected_lines": 1000},
            ripgrep_filter="data",
        ),
    )
    if is_error:
        assert filtered == raw
    else:
        assert filtered.text == "filtered"


def oauth_config():
    return {"callback_poll_seconds": 1.0, "refresh_margin_seconds": 30.0}


def test_stdio_close_terminates_descendants_holding_pipes(tmp_path):
    marker = tmp_path / "child-started"
    server = tmp_path / "server.py"
    server.write_text(
        "import pathlib, signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "subprocess.Popen([sys.executable, '-c', "
        "'import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'])\n"
        "pathlib.Path(sys.argv[1]).touch()\n"
        "time.sleep(30)\n"
    )
    shutdown = Shutdown()
    transport = mcp.StdioTransport(
        "descendant",
        [sys.executable, str(server), str(marker)],
        tmp_path,
        {},
        shutdown,
        shutdown_timeout_seconds=1,
    )
    deadline = time.monotonic() + 1
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists()

    transport.close()

    assert all(not reader.is_alive() for reader in transport._readers)
    # Clive reaps its server. The OS may not yet have reaped the orphaned
    # grandchild when the readers observe EOF and close returns.
    deadline = time.monotonic() + 1
    while True:
        try:
            os.killpg(transport._process.pid, 0)
        except ProcessLookupError:
            break
        if time.monotonic() >= deadline:
            os.killpg(transport._process.pid, signal.SIGKILL)
            message = "MCP process group survived transport close"
            raise AssertionError(message)
        time.sleep(0.01)


def test_shutdown_interrupts_a_server_still_starting(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; from pathlib import Path; "
                "from tests.tools.test_mcp import check_startup_shutdown; "
                "check_startup_shutdown(Path(sys.argv[1]))"
            ),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def check_startup_shutdown(tmp_path):
    started = tmp_path / "server-started"
    server = tmp_path / "server.py"
    server.write_text(
        "import pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).touch()\n"
        "time.sleep(8)\n"
    )
    shutdown = Shutdown()
    client = start_client(
        tmp_path,
        {"slow": local_server(server, started, timeout=30)},
        shutdown=shutdown,
    )
    try:
        deadline = time.monotonic() + 2
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert started.exists()

        before = time.monotonic()
        shutdown.close()
        elapsed = time.monotonic() - before

        assert elapsed < 1
        reader_names = {"slow-mcp-stdio-reader", "slow-mcp-stderr-reader"}
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            alive = {
                thread.name
                for thread in threading.enumerate()
                if thread.name in reader_names
            }
            if not alive:
                break
            time.sleep(0.01)
        assert alive == set()
    finally:
        shutdown.close()
        client.close()
        client.wait_until_ready(2)


def test_local_stdio_tools_are_discoverable_and_callable(tmp_path):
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
    client = start_client(
        tmp_path,
        {"my.server": local_server(server, environment={"GREETING": "hello"})},
    )
    try:
        client.wait_until_ready(2)
        catalog = client.snapshot()
        assert type(catalog.find_tool("mcp_status")) is McpStatusTool
        assert type(catalog.find_tool("mcp_call")) is McpCallTool
        assert all(
            isinstance(entry.tool, AICallableTool)
            for entry in catalog.entries()
        )
        assert call_live(client, "my.server", "say.hi").text == "hello"
        output = run_tool(client, "mcp_status", expected_arguments())
        status = json.loads(output.text)
        assert status["servers"][0]["status"] == "connected"
        assert status["servers"][0]["tools"] == 1
    finally:
        client.close()


def test_streamable_http_uses_headers_session_and_sse(tmp_path):
    received = []
    token_file = tmp_path / "credentials.json"
    token_file.write_text(json.dumps({"service": {"key": "secret"}}))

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

        @override
        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/mcp"
    client = start_client(
        tmp_path,
        {
            "docs": remote(
                url,
                timeout_seconds=2,
                headers={"X-Test": "yes"},
                bearer_token_file=str(token_file),
                bearer_token_json_path=["service", "key"],
                user_agent="custom-mcp-client/1",
            )
        },
        protocol_version="client-version",
    )
    try:
        client.wait_until_ready(2)
        assert call_live(client, "docs", "lookup").text == "found"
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
    assert received[0][0]["params"]["protocolVersion"] == "client-version"
    assert all(
        item["mcp-protocol-version"] == "client-version" for item in headers
    )
    assert all(item["authorization"] == "Bearer secret" for item in headers)
    assert all(item["user-agent"] == "custom-mcp-client/1" for item in headers)
    assert headers[-1]["mcp-session-id"] == "session-1"
    assert not any(item[0] == "delete" for item in received)


def test_subscription_mcp_refreshes_auth_and_rejects_account_switch(tmp_path):
    requests = []

    class Auth:
        def __init__(self):
            self.token = "first"
            self.account_id = "account-one"
            self.logged_in = True

        def matches_account(self, account_id):
            return self.logged_in and self.account_id == account_id

        def valid_credentials(self):
            if not self.logged_in:
                message = "Not signed in"
                raise NotAuthenticated(message)
            return Credentials(
                self.token, "refresh", self.account_id, time.time() + 3600
            )

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(
                self.rfile.read(int(self.headers["Content-Length"]))
            )
            requests.append((payload["method"], dict(self.headers)))
            if "id" not in payload:
                self.send_response(202)
                self.end_headers()
                return
            if payload["method"] == "initialize":
                result = {"serverInfo": {"name": "apps", "version": "1"}}
            elif payload["method"] == "tools/list":
                result = {"tools": [{"name": "lookup"}]}
            else:
                result = {"content": [{"type": "text", "text": "ok"}]}
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": result,
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        @override
        def log_message(self, format, *args):
            pass

    auth = Auth()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    client = start_client(
        tmp_path,
        {
            "apps": remote(
                f"http://127.0.0.1:{server.server_port}/mcp",
                timeout_seconds=2,
                headers={
                    "authorization": "Bearer unrelated",
                    "chatgpt-account-id": "other-account",
                },
            )
        },
        subscription_auths={"apps": (auth, "account-one")},
    )
    try:
        client.wait_until_ready(2)
        auth.token = "second"
        assert call_live(client, "apps", "lookup").text == "ok"
        auth.account_id = "account-two"
        result = call_live(client, "apps", "lookup")
        assert result.failed and "account changed" in result.text
        auth.logged_in = False
        result = call_live(client, "apps", "lookup")
        assert result.failed and "signed out" in result.text
    finally:
        client.close()
        server.shutdown()
        thread.join()
        server.server_close()
    headers = [
        {key.lower(): value for key, value in request[1].items()}
        for request in requests
    ]
    assert [item["authorization"] for item in headers] == [
        "Bearer first",
        "Bearer first",
        "Bearer first",
        "Bearer second",
    ]
    assert {item["chatgpt-account-id"] for item in headers} == {"account-one"}
    assert all(
        len([key for key in request[1] if key.lower() == "authorization"]) == 1
        for request in requests
    )
    assert not (tmp_path / "auth.json").exists()


def test_subscription_mcp_does_not_replay_tool_call_after_401(tmp_path):
    attempts = []

    class Auth:
        def matches_account(self, account_id):
            return account_id == "account-one"

        def valid_credentials(self):
            return Credentials(
                "token", "refresh", "account-one", time.time() + 3600
            )

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(
                self.rfile.read(int(self.headers["Content-Length"]))
            )
            method = payload["method"]
            attempts.append(method)
            if method == "tools/call":
                self.send_response(401)
                self.end_headers()
                return
            if "id" not in payload:
                self.send_response(202)
                self.end_headers()
                return
            result = (
                {"tools": [{"name": "lookup"}]}
                if method == "tools/list"
                else {"serverInfo": {"name": "apps", "version": "1"}}
            )
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": result,
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        @override
        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    client = start_client(
        tmp_path,
        {
            "apps": remote(
                f"http://127.0.0.1:{server.server_port}/mcp", timeout_seconds=2
            )
        },
        subscription_auths={"apps": (Auth(), "account-one")},
    )
    try:
        client.wait_until_ready(2)
        assert "401" in call_live(client, "apps", "lookup").text
    finally:
        client.close()
        server.shutdown()
        thread.join()
        server.server_close()
    assert attempts == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call",
    ]


def image_result(content, storage=None):
    class Connection:
        def call(self, name, arguments, cancel):
            return {"content": content}

    client = ToolCatalog([McpCallTool(ResponseService(Connection(), storage))])
    return run_tool(
        client,
        "mcp_call",
        mcp_arguments("remote", "image", "revision", **expected_arguments()),
    )


@pytest.mark.parametrize(
    ("mime", "image", "suffix"),
    [
        ("image/png", b"\x89PNG\r\n\x1a\nimage content", ".png"),
        ("image/jpeg", b"\xff\xd8\xffimage content", ".jpg"),
        ("image/gif", b"GIF89aimage content", ".gif"),
        ("image/webp", b"RIFF\x08\x00\x00\x00WEBPcontent", ".webp"),
    ],
)
def test_mcp_image_result_is_saved_privately_before_model_output(
    tmp_path, mime, image, suffix
):
    output = image_result(
        [
            {"type": "text", "text": "rendered"},
            {
                "type": "image",
                "mimeType": mime,
                "data": base64.b64encode(image).decode("ascii"),
            },
        ],
        tmp_path / "images",
    )
    result = json.loads(output.text)

    assert [item["type"] for item in result["mcp_image_content"]] == [
        "text",
        "image",
    ]
    assert result["mcp_image_content"][0]["text"] == "rendered"
    saved = result["mcp_image_content"][1]
    assert saved["mime"] == mime
    assert saved["image_path"].endswith(suffix)
    assert output.model_content == [
        {"type": "input_text", "text": "rendered"},
        {**saved, "type": "input_image"},
    ]
    assert output.display_text == (
        f"rendered\nImage saved: {saved['image_path']}"
    )
    assert os.path.isabs(saved["image_path"])
    path = tmp_path / "images" / os.path.basename(saved["image_path"])
    assert path.read_bytes() == image
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert "data" not in json.dumps(result)


@pytest.mark.parametrize(
    ("data", "limit", "expected"),
    [
        ("not-base64", 32, "base64"),
        (base64.b64encode(b"\x89PNG\r\n\x1a\nextra").decode(), 4, "large"),
        (base64.b64encode(b"GIF89aextra").decode(), 32, "MIME"),
    ],
)
def test_mcp_invalid_image_reports_error_without_leaking_data(
    tmp_path, monkeypatch, data, limit, expected
):
    monkeypatch.setattr(mcp, "_MCP_IMAGE_MAX_BYTES", limit)
    result = image_result(
        [{"type": "image", "mimeType": "image/png", "data": data}],
        tmp_path / "images",
    )

    assert result.failed and expected in result.text
    assert data not in result.text
    assert not (tmp_path / "images").exists()


def test_mcp_image_requires_storage_and_limits_image_count(tmp_path):
    encoded = base64.b64encode(b"\x89PNG\r\n\x1a\nimage").decode()
    content = [
        {"type": "image", "mimeType": "image/png", "data": encoded}
        for _ in range(mcp._MCP_IMAGE_MAX_COUNT + 1)
    ]
    unavailable = image_result([item.copy() for item in content])
    over_limit = image_result(content, tmp_path / "images")

    assert unavailable.failed and "storage is unavailable" in unavailable.text
    assert over_limit.failed and "too many images" in over_limit.text
    assert encoded not in unavailable.text + over_limit.text
    assert not (tmp_path / "images").exists()


def test_bearer_token_file_failure_does_not_expose_file_contents(tmp_path):
    token_file = tmp_path / "credentials.json"
    token_file.write_text('{"service": {"key": "secret"}}')

    with pytest.raises(mcp.McpError) as caught:
        mcp._bearer_headers({
            "bearer_token_file": str(token_file),
            "bearer_token_json_path": ["missing"],
        })
    assert str(caught.value) == "could not read configured bearer token"
    assert "secret" not in str(caught.value)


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

        @override
        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    endpoint["origin"] = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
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
            with urlopen(f"{redirect_uri}?{query}"):
                pass

        threading.Thread(target=callback).start()
        return True

    monkeypatch.setattr(mcp.webbrowser, "open", authorize)
    auth_path = tmp_path / "mcp-auth.json"
    client = start_client(
        tmp_path,
        {"secure": remote(endpoint["origin"] + "/mcp", timeout_seconds=2)},
        auth_path=auth_path,
    )
    try:
        deadline = time.monotonic() + 2
        while (
            not auth_path.is_file() or len(mcp_authorizations) < 2
        ) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert auth_path.is_file()
        assert [tool["name"] for tool in client.responses_tools()] == [
            "mcp_help",
            "mcp_call",
            "mcp_status",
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
        server_info = {}

        def availability_error(self):
            return None

        def tools(self, cancel):
            return [{"name": "ready", "inputSchema": {"type": "object"}}]

        def call(self, name, _arguments, cancel):
            return {"content": [{"type": "text", "text": name}]}

        def interrupt(self):
            pass

        def close(self):
            pass

    def connect(*_arguments, **_keywords):
        started.set()
        release.wait(2)
        return Connection()

    monkeypatch.setattr(mcp, "_connect", connect)
    before = time.monotonic()
    client = start_client(
        tmp_path,
        {"slow": remote("https://example.test/mcp", timeout_seconds=2)},
    )
    try:
        assert time.monotonic() - before < 0.5
        assert started.wait(0.5)
        assert [tool["name"] for tool in client.responses_tools()] == [
            "mcp_help",
            "mcp_call",
            "mcp_status",
        ]
        connecting_catalog = client.snapshot()
        output = run_tool(client, "mcp_status", expected_arguments())
        status = json.loads(output.text)
        assert status["servers"] == [
            {
                "name": "slow",
                "type": "remote",
                "status": "connecting",
                "tools": 0,
            }
        ]
        release.set()
        client.wait_until_ready(1)
        connected_catalog = client.snapshot()
        assert [entry.name for entry in connecting_catalog.entries()] == [
            "mcp_help",
            "mcp_call",
            "mcp_status",
        ]
        assert [entry.name for entry in connected_catalog.entries()] == [
            "mcp_help",
            "mcp_call",
            "mcp_status",
        ]
        statuses = client.wait_until_ready(1)
        assert statuses[0]["status"] == "connected"
    finally:
        release.set()
        client.close()


def test_mcp_snapshot_stays_fixed_when_connection_publishes(
    tmp_path, monkeypatch
):
    release = threading.Event()

    class Connection:
        server_info = {}

        def availability_error(self):
            return None

        def tools(self, cancel):
            release.wait(2)
            return [{"name": "ready", "inputSchema": {"type": "object"}}]

        def call(self, name, _arguments, cancel):
            return {"content": [{"type": "text", "text": name}]}

        def interrupt(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(mcp, "_connect", lambda *_args, **_kwargs: Connection())
    client = start_client(
        tmp_path,
        {"slow": remote("https://example.test/mcp", timeout_seconds=2)},
    )
    try:
        snapshot = client.snapshot()
        assert snapshot is client.snapshot()
        assert snapshot.responses_tools() is snapshot.responses_tools()
        release.set()
        client.wait_until_ready(1)

        assert [tool["name"] for tool in snapshot.responses_tools()] == [
            "mcp_help",
            "mcp_call",
            "mcp_status",
        ]
        current_snapshot = client.snapshot()
        assert current_snapshot is client.snapshot()
        assert current_snapshot is snapshot
        current = current_snapshot.responses_tools()
        assert [tool["name"] for tool in current] == [
            "mcp_help",
            "mcp_call",
            "mcp_status",
        ]
    finally:
        release.set()
        client.close()


def test_mcp_exact_server_identifiers_do_not_collide(tmp_path, monkeypatch):
    class Connection:
        server_info = {}

        def __init__(self, server):
            self._server = server

        def availability_error(self):
            return None

        def tools(self, cancel):
            return [{"name": "lookup", "inputSchema": {}}]

        def call(self, name, arguments, cancel):
            return {"content": [{"type": "text", "text": self._server}]}

        def close(self):
            pass

    monkeypatch.setattr(
        mcp, "_connect", lambda server, *_a, **_k: Connection(server)
    )
    definitions = {
        server: {"type": "remote", "enabled": True} for server in ("a.b", "a_b")
    }
    with Shutdown() as shutdown:
        client = mcp_service(
            definitions,
            tmp_path,
            shutdown=shutdown,
            shutdown_timeout_seconds=1,
            oauth_config=oauth_config(),
        )
        try:
            client.wait_until_ready(2)
            for server in definitions:
                arguments = live_arguments(
                    client, server, "lookup", **expected_arguments()
                )
                assert run_tool(client, "mcp_call", arguments).text == server
        finally:
            client.close()


def test_combined_client_keeps_builtin_and_external_routes():
    class Client(TestToolClient):
        def __init__(self, name):
            self.name = name

        def entries(self):
            return [self.entry({"name": self.name})]

        def invoke(self, name, fields, inputs, cancel, output_path):
            return ToolResult(f"{name}:{json.dumps(fields)}")

    combined = CombinedToolClient(Client("fs"), Client("docs_lookup"))
    snapshot = combined.snapshot()

    assert snapshot is combined.snapshot()
    assert snapshot.responses_tools() is snapshot.responses_tools()
    assert [item["name"] for item in combined.responses_tools()] == [
        "fs",
        "docs_lookup",
    ]
    assert run_tool(combined, "docs_lookup", expected_arguments()).text == (
        "docs_lookup:{}"
    )


def test_combined_client_filters_result_and_strips_filter_argument():
    class Client(TestToolClient):
        def __init__(self):
            self.arguments = None

        def entries(self):
            return [self.entry({"name": "lookup"})]

        def invoke(self, name, fields, inputs, cancel, output_path):
            self.arguments = fields
            return ToolResult('{"items":[1,2]}')

    class ResultFilter:
        def __init__(self):
            self.call = None

        def apply(self, result, name, text, cancel=None, *, cwd=None):
            self.call = (result, name, text, cancel)
            return ToolResult("filtered")

    client = Client()
    result_filter = ResultFilter()
    combined = CombinedToolClient(client, result_filter=result_filter)
    result = run_tool(
        combined,
        "lookup",
        {"json_query_filter": ".items", "expect": {"expected_lines": 1}},
    )

    definition = combined.responses_tools()[0]
    properties = definition["parameters"]["properties"]
    assert properties["ripgrep_filter"]["type"] == "string"
    assert properties["json_query_filter"]["type"] == "string"
    assert client.arguments == {}
    assert result_filter.call is not None
    assert result_filter.call[:3] == (
        ToolResult('{"items":[1,2]}'),
        "json_query_filter",
        ".items",
    )
    assert result.text == "filtered"


def test_combined_client_rejects_two_filters_before_calling_tool():
    class Client(TestToolClient):
        def __init__(self):
            self.called = False

        def entries(self):
            return [self.entry({"name": "lookup"})]

        def invoke(self, name, fields, inputs, cancel, output_path):
            self.called = True
            return ToolResult("unreachable")

    client = Client()
    combined = CombinedToolClient(client)
    result = run_tool(
        combined,
        "lookup",
        {"ripgrep_filter": "needle", "json_query_filter": ".items"},
    )

    assert result.failed
    assert (
        result.failure_summary == "only one tool result filter may be provided"
    )
    assert not client.called


def test_combined_client_does_not_offer_recursive_filters():
    catalog = ToolCatalog((RipgrepTool(None), JsonQueryTool(None)))
    client = CombinedToolClient(catalog)
    definitions = client.responses_tools()

    for definition in definitions:
        properties = definition["parameters"]["properties"]
        assert "ripgrep_filter" not in properties
        assert "json_query_filter" not in properties
        result = run_tool(
            client, definition["name"], {"ripgrep_filter": "needle"}
        )
        assert (
            result.failure_summary == "this tool does not accept result filters"
        )


def test_combined_client_does_not_filter_primary_error():
    class Client(TestToolClient):
        def entries(self):
            return [self.entry({"name": "lookup"})]

        def invoke(self, name, fields, inputs, cancel, output_path):
            return ToolResult.from_details(
                {"status": "error", "reason": "bad input"}, failed=True
            )

    class ResultFilter:
        def __init__(self):
            self.called = False

        def apply(self, _result, _name, _text, cancel=None):
            del cancel
            self.called = True
            return ToolResult("hidden")

    result_filter = ResultFilter()
    combined = CombinedToolClient(Client(), result_filter=result_filter)
    result = run_tool(combined, "lookup", {"ripgrep_filter": "bad"})

    assert result.failed
    assert result.details == {"status": "error", "reason": "bad input"}
    assert not result_filter.called


def test_mcp_status_reports_disabled_and_failed_servers(tmp_path, monkeypatch):
    def fail(*_arguments, **_keywords):
        message = "connection refused"
        raise RuntimeError(message)

    monkeypatch.setattr(mcp, "_connect", fail)
    client = start_client(
        tmp_path,
        {
            "disabled": {"type": "remote", "enabled": False},
            "failed": remote("https://example.test/mcp", timeout_seconds=1),
        },
    )
    try:
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            result = json.loads(
                run_tool(client, "mcp_status", expected_arguments()).text
            )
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
        arguments = {"extra": True, "expect": {"expected_lines": 1000}}
        error = run_tool(client, "mcp_status", arguments)
        assert error.failed
        assert error.text == (
            'MCP tool error:\n{"error": "arguments must be an empty object"}'
        )
    finally:
        client.close()
