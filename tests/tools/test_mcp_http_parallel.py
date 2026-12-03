import json
import queue
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

import pytest

from clive.providers.http import Cancellation
from clive.tools import mcp
from clive.tools.mcp import McpAuthStore
from clive.worker_thread import Shutdown
from tests.mcp_support import live_arguments
from tests.mcp_support import mcp_service
from tests.tool_server import run_tool
from tests.tools.test_mcp_cancellation import Call


class Clock:
    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now

    def monotonic(self):
        return time.monotonic()


class Endpoint(ThreadingHTTPServer):
    request_queue_size = 32

    def __init__(self, *, block_refresh=False):
        super().__init__(("127.0.0.1", 0), Handler)
        self.requests = queue.Queue()
        self.slow_entered = queue.Queue()
        self.release = threading.Event()
        self.block_refresh = block_refresh
        self.refresh_entered = threading.Event()


class Handler(BaseHTTPRequestHandler):
    server: Endpoint

    def log_message(self, format, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/token":
            self.server.requests.put(("token", dict(self.headers)))
            if self.server.block_refresh:
                self.server.refresh_entered.set()
                self.server.release.wait(3)
            self.reply({
                "access_token": "renewed",
                "refresh_token": "rotated",
                "expires_in": 100,
            })
            return
        request = json.loads(body)
        self.server.requests.put((request, dict(self.headers)))
        if "id" not in request:
            self.send_response(202)
            self.end_headers()
            return
        method = request["method"]
        mode = request.get("params", {}).get("arguments", {}).get("mode")
        if mode == "reject":
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if mode == "slow":
            self.server.slow_entered.put(request["id"])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                while not self.server.release.wait(0.01):
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
            except OSError:
                pass
            return
        if method == "tools/list":
            result = {"tools": [{"name": "test", "inputSchema": {}}]}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": mode}]}
        else:
            result = {}
        session = "established" if method == "initialize" else "replacement"
        self.reply({"id": request["id"], "result": result}, session)

    def reply(self, value, session=None):
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if session is not None:
            self.send_header("Mcp-Session-Id", session)
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def endpoint(tmp_path, timeout=2, token=None, *, block_refresh=False):
    server = Endpoint(block_refresh=block_refresh)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    store = McpAuthStore(tmp_path / "auth.json")
    if token is not None:
        store.set(
            "remote",
            origin + "/mcp",
            {
                "token": token,
                "client": {"client_id": "test"},
                "metadata": {"token_endpoint": origin + "/token"},
            },
        )
    shutdown = Shutdown()
    client = mcp_service(
        {
            "remote": {
                "type": "remote",
                "enabled": True,
                "timeout_seconds": timeout,
                "url": origin + "/mcp",
                "headers": {"X-Test": "immutable"},
            }
        },
        tmp_path,
        store,
        shutdown=shutdown,
        shutdown_timeout_seconds=1,
        oauth_config={
            "callback_poll_seconds": 0.01,
            "refresh_margin_seconds": 0.01,
        },
    )
    try:
        if not block_refresh:
            assert client.wait_until_ready(2)[0]["status"] == "connected"
        yield client, server
    finally:
        client.close()
        server.release.set()
        shutdown.close()
        server.shutdown()
        thread.join(2)
        server.server_close()


def call(client, mode):
    return run_tool(
        client,
        "mcp_call",
        live_arguments(
            client,
            "remote",
            "test",
            {"mode": mode},
            expect={"expected_lines": 1},
        ),
    ).text


def drain(requests):
    result = []
    while True:
        try:
            result.append(requests.get_nowait())
        except queue.Empty:
            return result


def test_fast_http_call_finishes_while_same_endpoint_call_is_hung(tmp_path):
    with endpoint(tmp_path) as (client, server):
        cancel = Cancellation()
        slow = Call(client, "slow", cancel)
        server.slow_entered.get(timeout=1)
        fast = Call(client, "fast", None)
        try:
            assert fast.result(0.5) == "fast"
            assert slow.results.empty()
            cancel.cancel()
            assert "interrupt" in slow.result(0.5)
        finally:
            server.release.set()
            slow.thread.join(3)
            fast.thread.join(3)


def test_parallel_http_cancellation_is_isolated_and_close_stops_all(tmp_path):
    with endpoint(tmp_path) as (client, server):
        cancel = Cancellation()
        first = Call(client, "slow", cancel)
        server.slow_entered.get(timeout=1)
        second = Call(client, "slow", None)
        try:
            server.slow_entered.get(timeout=0.5)
            cancel.cancel()
            assert "interrupt" in first.result(0.5)
            assert second.results.empty()
            assert call(client, "fast") == "fast"
            client.close()
            assert "interrupt" in second.result(0.5)
        finally:
            server.release.set()
            first.thread.join(3)
            second.thread.join(3)


def test_http_initialize_session_remains_immutable(tmp_path):
    with endpoint(tmp_path) as (client, server):
        for mode in ("first", "second"):
            assert call(client, mode) == mode
        requests = drain(server.requests)
        headers = [
            headers
            for request, headers in requests
            if request["method"] != "initialize"
        ]
        assert all(item["Mcp-Session-Id"] == "established" for item in headers)
        assert all(item["X-Test"] == "immutable" for item in headers)


def test_http_requests_have_independent_unique_ids(tmp_path):
    with endpoint(tmp_path) as (client, server):
        calls = [Call(client, str(index), None) for index in range(12)]
        assert [item.result(1) for item in calls] == [str(i) for i in range(12)]
        ids = [
            request["id"]
            for request, _headers in drain(server.requests)
            if "id" in request
        ]
        assert all(isinstance(value, str) for value in ids)
        assert len(ids) == len(set(ids))


@pytest.mark.parametrize("now", [1001.0, 1002.0])
def test_expired_credentials_block_tool_call_without_http(
    tmp_path, monkeypatch, now
):
    clock = Clock()
    monkeypatch.setattr(mcp, "time", clock)
    token = {"access_token": "cached", "expires_at": 1001.0}
    with endpoint(tmp_path, token=token) as (client, server):
        drain(server.requests)
        clock.now = now
        assert "reauthenticat" in call(client, "never-send").lower()
        assert "unavailable" in call(client, "never-send")
        assert drain(server.requests) == []


def test_rejected_auth_does_not_replay_and_blocks_followup_calls(tmp_path):
    with endpoint(tmp_path) as (client, server):
        drain(server.requests)
        assert "reauthenticat" in call(client, "reject").lower()
        assert "reauthenticat" in call(client, "never-send").lower()
        assert "unavailable" in call(client, "never-send")
        requests = drain(server.requests)
        assert len(requests) == 1
        assert requests[0][0]["params"]["arguments"]["mode"] == "reject"
        result = run_tool(
            client, "mcp_status", {"expect": {"expected_lines": 10}}
        )
        status = result.details["servers"][0]
        assert status["status"] == "failed"
        assert "reauthenticat" in status["error"]
        assert status["tools"] == 0
        assert {tool["name"] for tool in client.responses_tools()} == {
            "mcp_call",
            "mcp_help",
            "mcp_status",
        }


def test_one_http_timeout_does_not_block_other_calls(tmp_path):
    with endpoint(tmp_path, timeout=1) as (client, server):
        slow = Call(client, "slow", None)
        server.slow_entered.get(timeout=1)
        fast = Call(client, "fast", None)
        try:
            assert fast.result(0.5) == "fast"
            assert "timed out" in slow.result(1.5)
            assert call(client, "after") == "after"
        finally:
            server.release.set()
            slow.thread.join(2)
            fast.thread.join(2)


def test_expired_oauth_refreshes_during_setup_before_tools(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(mcp, "time", Clock())
    token = {
        "access_token": "old",
        "expires_at": 999.0,
        "refresh_token": "original",
    }
    with endpoint(tmp_path, token=token) as (client, server):
        assert call(client, "ready") == "ready"
        requests = drain(server.requests)
        assert requests[0][0] == "token"
        assert sum(request == "token" for request, _headers in requests) == 1
        assert all(
            headers["Authorization"] == "Bearer renewed"
            for request, headers in requests
            if request != "token"
        )


def test_http_tools_are_unavailable_until_authentication_finishes(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(mcp, "time", Clock())
    token = {
        "access_token": "old",
        "expires_at": 999.0,
        "refresh_token": "original",
    }
    with endpoint(tmp_path, token=token, block_refresh=True) as resources:
        client, server = resources
        assert server.refresh_entered.wait(1)
        assert {tool["name"] for tool in client.responses_tools()} == {
            "mcp_call",
            "mcp_help",
            "mcp_status",
        }
        assert client.server_statuses()[0]["status"] == "connecting"
        assert [request for request, _headers in drain(server.requests)] == [
            "token"
        ]
        server.release.set()
        assert client.wait_until_ready(1)[0]["status"] == "connected"
        assert call(client, "authenticated") == "authenticated"
