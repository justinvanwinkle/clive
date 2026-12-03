import json
import queue
import socket
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

import pytest

from clive import tool_expectation
from clive.providers.http import Cancellation
from clive.tools.arguments import split_tool_input
from clive.tools.mcp import McpAuthStore
from clive.tools.mcp import McpError
from clive.tools.mcp import McpRequest
from clive.tools.mcp import OAuthCallback
from clive.worker_thread import Shutdown
from tests.mcp_support import live_arguments
from tests.mcp_support import mcp_service
from tests.tool_server import run_tool
from tests.tool_server import work_for


class InterruptibleResource:
    def __init__(self):
        self.interrupted = threading.Event()

    def interrupt(self):
        self.interrupted.set()


def test_cancellation_pulls_registered_resource_before_returning():
    cancellation = Cancellation()
    resource = InterruptibleResource()
    with cancellation.blocking_on(resource):
        cancellation.cancel()
        assert resource.interrupted.is_set()
    cancellation.reset()
    next_resource = InterruptibleResource()
    with cancellation.blocking_on(next_resource):
        assert not next_resource.interrupted.is_set()
    cancellation.cancel()
    assert not next_resource.interrupted.is_set()


def test_cancel_interrupts_oauth_listener_without_periodic_wakeups():
    cancel = Cancellation()
    operation = McpRequest(2, threading.Condition())
    ready = threading.Event()
    results = queue.Queue()

    def wait_for_browser():
        try:
            with (
                operation,
                cancel.blocking_on(operation),
                OAuthCallback(2, 20, operation) as callback,
            ):
                operation.attach_socket(callback._server.socket)
                ready.set()
                callback.wait("test-state")
        except Exception as error:
            results.put(str(error))

    thread = threading.Thread(target=wait_for_browser)
    thread.start()
    assert ready.wait(1)
    cancel.cancel()
    assert "interrupted" in results.get(timeout=0.5)
    thread.join(1)
    assert not thread.is_alive()


class HungMcpServer(ThreadingHTTPServer):
    def __init__(self, mode):
        super().__init__(("127.0.0.1", 0), McpHandler)
        self.mode = mode
        self.entered = threading.Event()
        self.release = threading.Event()
        self.requests = queue.Queue()


class McpHandler(BaseHTTPRequestHandler):
    server: HungMcpServer

    def log_message(self, format, *args):
        pass

    def do_POST(self):
        request = json.loads(
            self.rfile.read(int(self.headers["Content-Length"]))
        )
        self.server.requests.put(request)
        method = request["method"]
        if "id" not in request:
            self.send_response(202)
            self.end_headers()
            return
        if method == "tools/list":
            result = {
                "tools": [{"name": "test", "inputSchema": {"type": "object"}}]
            }
        elif method == "tools/call":
            mode = request["params"]["arguments"].get("mode", "json")
            if mode in {"heartbeat", "headers", "error-body"}:
                self.server.entered.set()
                if mode == "headers":
                    self.server.release.wait(3)
                    return
                self.send_response(500 if mode == "error-body" else 200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    while not self.server.release.wait(0.01):
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
                except OSError:
                    pass
                return
            result = {"content": [{"type": "text", "text": "healthy"}]}
        else:
            if self.server.mode == "startup":
                self.server.entered.set()
                self.server.release.wait(3)
                return
            result = {}
        body = json.dumps({"id": request["id"], "result": result}).encode()
        mode = request.get("params", {}).get("arguments", {}).get("mode")
        content_type = "application/json"
        if mode == "sse":
            body = b"data: " + body + b"\n\n"
            content_type = "text/event-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def remote_client(tmp_path, timeout, mode="normal"):
    server = HungMcpServer(mode)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    shutdown = Shutdown()
    client = mcp_service(
        {
            "remote": {
                "type": "remote",
                "enabled": True,
                "timeout_seconds": timeout,
                "url": f"http://127.0.0.1:{server.server_port}/mcp",
            }
        },
        tmp_path,
        McpAuthStore(tmp_path / "auth.json"),
        shutdown=shutdown,
        shutdown_timeout_seconds=1,
        oauth_config={
            "callback_poll_seconds": 0.01,
            "refresh_margin_seconds": 30.0,
        },
    )
    try:
        if mode != "startup":
            client.wait_until_ready(2)
        yield client, server, shutdown
    finally:
        server.release.set()
        client.close()
        shutdown.close()
        client.wait_until_ready(2)
        server.shutdown()
        thread.join(2)
        server.server_close()


def arguments(client, mode):
    return live_arguments(
        client, "remote", "test", {"mode": mode}, expect={"expected_lines": 100}
    )


def call_text(client, mode, cancel=None):
    return run_tool(client, "mcp_call", arguments(client, mode), cancel).text


class Call:
    def __init__(self, client, mode, cancel, *, invoke=call_text):
        self.results = queue.Queue()
        self.thread = threading.Thread(
            target=self.run, args=(invoke, client, mode, cancel)
        )
        self.thread.start()

    def run(self, invoke, client, mode, cancel):
        self.results.put(invoke(client, mode, cancel))

    def result(self, timeout):
        result = self.results.get(timeout=timeout)
        self.thread.join(timeout)
        assert not self.thread.is_alive()
        return result


class RegisteredCancellation(Cancellation):
    def __init__(self):
        super().__init__()
        self.registered = threading.Event()

    @contextmanager
    def blocking_on(self, resource):
        with super().blocking_on(resource):
            self.registered.set()
            yield resource


@pytest.mark.parametrize("mode", ["heartbeat", "headers", "error-body"])
def test_inflight_cancel_interrupts_http_and_allows_next_call(tmp_path, mode):
    with remote_client(tmp_path, 2) as (client, server, _shutdown):
        cancel = Cancellation()
        call = Call(client, mode, cancel)
        assert server.entered.wait(1)
        cancel.cancel()
        try:
            result = call.result(0.5)
            assert "interrupt" in result.lower()
            assert call_text(client, "json") == "healthy"
        finally:
            server.release.set()
            call.thread.join(3)


def test_heartbeats_cannot_extend_total_request_timeout(tmp_path):
    with remote_client(tmp_path, 0.15) as (client, server, _shutdown):
        call = Call(client, "heartbeat", Cancellation())
        assert server.entered.wait(1)
        try:
            assert "timed out" in call.result(0.6).lower()
            assert call_text(client, "sse") == "healthy"
        finally:
            server.release.set()
            call.thread.join(3)


def test_tool_expectation_deadline_interrupts_mcp_request(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(tool_expectation, "EXPECTATION_TIME_TOLERANCE", 0.1)
    expectation = {"expected_time": 0}
    with remote_client(tmp_path, 2) as (client, server, shutdown):
        output, status, elapsed = work_for(
            client.find_entry("mcp_call"),
            split_tool_input(
                tmp_path,
                **(arguments(client, "heartbeat") | {"expect": expectation}),
            ),
            tmp_path,
            shutdown=shutdown,
        ).run(Cancellation())
        assert server.entered.is_set()
        assert status == "timeout"
        assert elapsed < 1
        result = output.details["rejected_tool_result"]
        assert result["exceeded"] == ["expected_time"]
        assert call_text(client, "json") == "healthy"


def test_cancelled_connection_waiter_does_not_interrupt_active_call(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        port = listener.getsockname()[1]
        with stdio_client(tmp_path, "response", 2, port) as client:
            first_cancel = Cancellation()
            first = Call(client, "hang", first_cancel)
            with listener.accept()[0] as peer:
                peer.settimeout(2)
                assert peer.recv(7) == b"entered"
            waiter_cancel = RegisteredCancellation()
            waiter = Call(client, "json", waiter_cancel)
            assert waiter_cancel.registered.wait(1)
            waiter_cancel.cancel()
            try:
                assert "interrupt" in waiter.result(0.5).lower()
                assert first.results.empty()
                first_cancel.cancel()
                assert "interrupt" in first.result(0.5).lower()
                assert call_text(client, "json") == "healthy"
            finally:
                first_cancel.cancel()
                first.thread.join(3)
                waiter.thread.join(3)


def test_precancelled_request_has_no_server_side_effect(tmp_path):
    with remote_client(tmp_path, 1) as (client, server, _shutdown):
        cancel = Cancellation()
        cancel.cancel()
        assert "interrupted" in call_text(client, "json", cancel)
        requests = []
        while not server.requests.empty():
            requests.append(server.requests.get_nowait())
        assert not any(item["method"] == "tools/call" for item in requests)


def test_shutdown_finishes_pending_http_startup(tmp_path):
    with remote_client(tmp_path, 2, "startup") as (client, server, shutdown):
        assert server.entered.wait(1)
        shutdown.close()
        statuses = client.wait_until_ready(0.5)
        assert statuses[0]["status"] == "failed"


def test_failed_startup_reports_prior_error_without_dispatching_tool(tmp_path):
    with remote_client(tmp_path, 0.15, "startup") as (
        client,
        server,
        _shutdown,
    ):
        assert server.entered.wait(1)
        statuses = client.wait_until_ready(1)
        assert statuses[0]["status"] == "failed"
        assert "timed out" in statuses[0]["error"]

        with pytest.raises(McpError) as caught:
            client._transport.catalog_for(
                "remote", cancel=Cancellation(), timeout=90
            ).connection.call("test", {}, Cancellation())

        message = str(caught.value)
        assert "unavailable" in message
        assert "Previous connection failure" in message
        assert "No tool call was dispatched" in message
        assert "timed out" in message
        assert server.requests.get_nowait()["method"] == "initialize"
        assert server.requests.empty()


def test_close_interrupts_connected_request(tmp_path):
    with remote_client(tmp_path, 2) as (client, server, _shutdown):
        call = Call(client, "heartbeat", Cancellation())
        assert server.entered.wait(1)
        try:
            client.close()
            assert "interrupt" in call.result(0.5).lower()
        finally:
            server.release.set()
            call.thread.join(3)


def test_successive_json_and_sse_requests_remain_usable(tmp_path):
    with remote_client(tmp_path, 1) as (client, _server, _shutdown):
        for mode in ("json", "sse", "json", "sse"):
            assert call_text(client, mode) == "healthy"


def test_completed_call_cancellation_cannot_reach_next_request(tmp_path):
    with remote_client(tmp_path, 2) as (client, server, _shutdown):
        previous_cancel = Cancellation()
        assert call_text(client, "json", previous_cancel) == "healthy"
        active_cancel = Cancellation()
        active = Call(client, "heartbeat", active_cancel)
        assert server.entered.wait(1)
        try:
            previous_cancel.cancel()
            assert active.results.empty()
            active_cancel.cancel()
            assert "interrupted" in active.result(0.5)
        finally:
            server.release.set()
            active.thread.join(3)


@contextmanager
def stdio_client(tmp_path, behavior, timeout, notification_port=None):
    server = tmp_path / "mcp_server.py"
    server.write_text(
        "import json, os, socket, sys, threading\n"
        "def notify():\n"
        " port = os.environ.get('MCP_TEST_PORT')\n"
        " if port:\n"
        "  with socket.create_connection(('127.0.0.1', int(port)), 2) as s:\n"
        "   s.sendall(b'entered')\n"
        "for line in sys.stdin:\n"
        " request = json.loads(line)\n"
        " if 'id' not in request: continue\n"
        " method = request['method']\n"
        " if method == 'tools/list':\n"
        "  result = {'tools': [{'name': 'test', 'inputSchema': {}}]}\n"
        " elif method == 'tools/call':\n"
        "  if request['params']['arguments'].get('mode') == 'hang':\n"
        "   notify()\n"
        "   continue\n"
        "  result = {'content': [{'type': 'text', 'text': 'healthy'}]}\n"
        " else: result = {}\n"
        " print(json.dumps({'id': request['id'], 'result': result}), "
        "flush=True)\n"
        " if method == 'tools/list' and sys.argv[1] == 'blocked-write':\n"
        "  if os.environ.get('MCP_TEST_PORT'):\n"
        "   sys.stdin.read(1)\n"
        "   notify()\n"
        "  threading.Event().wait(10)\n"
    )
    shutdown = Shutdown()
    client = mcp_service(
        {
            "remote": {
                "type": "local",
                "enabled": True,
                "timeout_seconds": timeout,
                "command": [sys.executable, str(server), behavior],
                "environment": (
                    {}
                    if notification_port is None
                    else {"MCP_TEST_PORT": str(notification_port)}
                ),
            }
        },
        tmp_path,
        shutdown=shutdown,
        shutdown_timeout_seconds=1,
        oauth_config={
            "callback_poll_seconds": 0.01,
            "refresh_margin_seconds": 30.0,
        },
    )
    try:
        client.wait_until_ready(2)
        yield client
    finally:
        client.close()
        shutdown.close()


def test_stdio_response_timeout_preserves_connection(tmp_path):
    with stdio_client(tmp_path, "normal", 0.15) as client:
        assert "timed out" in call_text(client, "hang")
        assert call_text(client, "json") == "healthy"


def test_stdio_blocked_write_is_bounded_and_close_does_not_deadlock(tmp_path):
    with stdio_client(tmp_path, "blocked-write", 0.15) as client:
        call = Call(client, "x" * 1000000, Cancellation())
        result = call.result(0.7)
        assert "timed out" in result or "interrupted" in result
        assert "interrupt" in call_text(client, "json")


@pytest.mark.parametrize("phase", ["response", "blocked-write"])
def test_stdio_cancel_pulls_blocked_operation(tmp_path, phase):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        port = listener.getsockname()[1]
        mode = "hang" if phase == "response" else "x" * 1000000
        with stdio_client(tmp_path, phase, 2, port) as client:
            cancel = Cancellation()
            call = Call(client, mode, cancel)
            with listener.accept()[0] as peer:
                peer.settimeout(2)
                assert peer.recv(7) == b"entered"
            cancel.cancel()
            assert "interrupt" in call.result(0.5)
            result = call_text(client, "json")
            if phase == "response":
                assert result == "healthy"
            else:
                assert "interrupt" in result
