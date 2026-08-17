import json
import threading
import time
from compression import zstd
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

import pytest

from clive.providers.codex import Codex
from clive.providers.http import Cancellation
from clive.providers.http import RequestCancelled
from clive.providers.openai import ResponsesClient


class Credentials:
    access_token = "token"
    account_id = "account"


class FakeAuth:
    def valid_credentials(self):
        return Credentials()


@pytest.fixture
def responses_server():
    received = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            received["headers"] = dict(self.headers)
            compressed_body = self.rfile.read(length)
            received["payload"] = json.loads(zstd.decompress(compressed_body))
            completed = {
                "type": "response.completed",
                "response": {
                    "id": "resp_test",
                    "output": [],
                    "usage": {
                        "input_tokens": 2600,
                        "output_tokens": 180,
                        "input_tokens_details": {
                            "cached_tokens": 2000,
                            "cache_write_tokens": 400,
                        },
                    },
                },
            }
            body = (
                b'data: {"type":"response.output_text.delta",'
                b'"delta":"hello"}\n\n'
                b'data: {"type":"response.output_text.delta",'
                b'"delta":" world"}\n\n'
                b'data: {"type":"response.output_item.done","item":'
                b'{"type":"reasoning","encrypted_content":"encrypted",'
                b'"summary":[]}}\n\n'
                b'data: {"type":"response.output_item.done","item":'
                b'{"type":"message","role":"assistant","phase":"final",'
                b'"content":[{"type":"output_text",'
                b'"text":"<response>hello world</response>"}]}}\n\n'
                + f"data: {json.dumps(completed)}\n\n".encode()
            )
            body = zstd.compress(body, level=4)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Encoding", "zstd")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_port}/responses"
        yield endpoint, received
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@contextmanager
def serving(body):
    """Serve one fixed server-sent event stream over loopback."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            payload = zstd.compress(body, level=4)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Encoding", "zstd")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/responses"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def stream_of(body):
    with serving(body) as endpoint:
        stream = ResponsesClient(endpoint, {}).stream_text(
            model="test-model",
            input_items=[],
            instructions="system prompt",
            prompt_cache_key="ABCDEFGH",
            reasoning_effort="medium",
        )
        return "".join(stream)


COMPLETED_EVENT = (
    b'data: {"type":"response.completed","response":{"id":"r",'
    b'"output":[],"usage":null}}\n\n'
)


def test_reasoning_summary_streams_as_an_escaped_reasoning_element():
    body = (
        b'data: {"type":"response.reasoning_summary_part.added",'
        b'"part":{}}\n\n'
        b'data: {"type":"response.reasoning_summary_text.delta",'
        b'"delta":"weighing "}\n\n'
        b'data: {"type":"response.reasoning_summary_text.delta",'
        b'"delta":"a & b"}\n\n'
        b'data: {"type":"response.reasoning_summary_text.done",'
        b'"text":"weighing a & b"}\n\n'
        b'data: {"type":"response.output_text.delta","delta":"done"}\n\n'
        + COMPLETED_EVENT
    )

    assert stream_of(body) == "<reasoning>weighing a &amp; b</reasoning>\ndone"


def test_unclosed_reasoning_summary_closes_before_response_text():
    """A provider that omits the done event must not leave it open."""
    body = (
        b'data: {"type":"response.reasoning_summary_text.delta",'
        b'"delta":"thinking"}\n\n'
        b'data: {"type":"response.output_text.delta","delta":"done"}\n\n'
        + COMPLETED_EVENT
    )

    assert stream_of(body) == "<reasoning>thinking</reasoning>\ndone"


def test_stream_response_sends_session_id_and_yields_deltas(responses_server):
    endpoint, received = responses_server
    client = Codex(
        FakeAuth(),
        {
            "endpoint": endpoint,
            "model": "test-model",
            "originator": "clive",
            "reasoning_effort": "medium",
        },
        "system prompt",
        "ABCDEFGH",
    )
    conversation = [
        {"role": "user", "content": [{"type": "input_text", "text": "hello?"}]}
    ]

    stream = client.stream_response(conversation)
    deltas = []
    while True:
        try:
            deltas.append(next(stream))
        except StopIteration as completed:
            response = completed.value
            break

    assert deltas == ["hello", " world"]
    assert response["usage"] == {
        "input_tokens": 2600,
        "output_tokens": 180,
        "input_tokens_details": {
            "cached_tokens": 2000,
            "cache_write_tokens": 400,
        },
    }
    assert response["output"] == [
        {"type": "reasoning", "encrypted_content": "encrypted", "summary": []},
        {
            "type": "message",
            "role": "assistant",
            "phase": "final",
            "content": [
                {
                    "type": "output_text",
                    "text": "<response>hello world</response>",
                }
            ],
        },
    ]
    assert received["payload"] == {
        "model": "test-model",
        "include": ["reasoning.encrypted_content"],
        "instructions": "system prompt",
        "prompt_cache_key": "ABCDEFGH",
        "reasoning": {"effort": "medium", "summary": "auto"},
        "input": conversation,
        "store": False,
        "stream": True,
    }
    received_headers = received["headers"]
    assert isinstance(received_headers, dict)
    headers = {name.lower(): value for name, value in received_headers.items()}
    assert headers["authorization"] == "Bearer token"
    assert headers["accept-encoding"] == "zstd"
    assert headers["content-encoding"] == "zstd"
    assert headers["session_id"] == "ABCDEFGH"


def test_stream_response_includes_tools_in_payload(responses_server):
    endpoint, received = responses_server
    client = Codex(
        FakeAuth(),
        {
            "endpoint": endpoint,
            "model": "test-model",
            "originator": "clive",
            "reasoning_effort": "medium",
        },
        "system prompt",
        "ABCDEFGH",
    )
    tools = [
        {
            "type": "function",
            "name": "fs",
            "description": "file operations",
            "parameters": {"type": "object"},
            "strict": False,
        }
    ]

    stream = client.stream_response(
        [{"role": "user", "content": [{"type": "input_text", "text": "x"}]}],
        tools=tools,
    )
    list(stream)

    assert received["payload"]["tools"] == tools


def test_codex_declares_tool_support():
    client = Codex(
        FakeAuth(),
        {
            "endpoint": "https://example.invalid",
            "model": "test-model",
            "originator": "clive",
            "reasoning_effort": "medium",
        },
        "system prompt",
        "ABCDEFGH",
    )

    assert client.supports_tools is True


@pytest.fixture
def stalling_server():
    """A model that thinks for a long time before its first token."""
    started = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            started.set()
            time.sleep(30)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/responses", started
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_cancelling_abandons_a_request_waiting_for_its_first_token(
    stalling_server,
):
    endpoint, started = stalling_server
    cancel = Cancellation()
    stream = ResponsesClient(endpoint, {}).stream_text(
        model="model",
        input_items=[],
        instructions="",
        prompt_cache_key="key",
        reasoning_effort="low",
        cancel=cancel,
    )

    def cancel_once_waiting():
        started.wait(5)
        cancel.cancel()

    threading.Thread(target=cancel_once_waiting, daemon=True).start()
    start = time.perf_counter()
    with pytest.raises(RequestCancelled):
        for _ in stream:
            pass

    # Far below the server's 30s stall: the read did not wait it out.
    assert time.perf_counter() - start < 10


def test_cancelling_before_the_request_never_sends_it(responses_server):
    endpoint, received = responses_server
    cancel = Cancellation()
    cancel.cancel()
    stream = ResponsesClient(endpoint, {}).stream_text(
        model="model",
        input_items=[],
        instructions="",
        prompt_cache_key="key",
        reasoning_effort="low",
        cancel=cancel,
    )

    with pytest.raises(RequestCancelled):
        for _ in stream:
            pass

    assert received == {}


@pytest.fixture
def slow_header_server():
    """A server that accepts the request but withholds its headers."""
    accepted = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            accepted.set()
            time.sleep(30)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/responses", accepted
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_cancelling_abandons_a_request_still_awaiting_headers(
    slow_header_server,
):
    endpoint, accepted = slow_header_server
    cancel = Cancellation()
    stream = ResponsesClient(endpoint, {}).stream_text(
        model="model",
        input_items=[],
        instructions="",
        prompt_cache_key="key",
        reasoning_effort="low",
        cancel=cancel,
    )

    def cancel_once_accepted():
        accepted.wait(5)
        cancel.cancel()

    threading.Thread(target=cancel_once_accepted, daemon=True).start()
    start = time.perf_counter()
    with pytest.raises(RequestCancelled):
        for _ in stream:
            pass

    # No reply had been sent at all, so this can only pass if the socket
    # was reachable before the response existed.
    assert time.perf_counter() - start < 10
