import json
import stat
import threading
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

import pytest

from clive.auth import NotAuthenticated
from clive.providers.anthropic import Anthropic
from clive.providers.anthropic import AnthropicAuth
from clive.providers.anthropic import ClaudeSubscriptionAuth
from clive.providers.meridian import MeridianEndpoint


@pytest.fixture
def messages_server():
    received = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/health":
                self.send_error(404)
                return
            status = received.get("health_status", "healthy")
            body = json.dumps({"status": status}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            received["headers"] = dict(self.headers)
            received["payload"] = json.loads(self.rfile.read(length))
            if self.path == "/error":
                body = (
                    b"event: error\n"
                    b'data: {"type":"error","error":'
                    b'{"type":"overloaded_error","message":"busy"}}\n\n'
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = (
                b"event: message_start\n"
                b'data: {"type":"message_start","message":{"id":"msg_test",'
                b'"usage":{"input_tokens":600,'
                b'"cache_creation_input_tokens":300,'
                b'"cache_read_input_tokens":2100}}}\n\n'
                b"event: content_block_start\n"
                b'data: {"type":"content_block_start","index":0,'
                b'"content_block":{"type":"text","text":""}}\n\n'
                b"event: content_block_delta\n"
                b'data: {"type":"content_block_delta","index":0,'
                b'"delta":{"type":"text_delta","text":"hello"}}\n\n'
                b"event: ping\n"
                b'data: {"type":"ping"}\n\n'
                b"event: content_block_delta\n"
                b'data: {"type":"content_block_delta","index":0,'
                b'"delta":{"type":"text_delta","text":" world"}}\n\n'
                b"event: content_block_stop\n"
                b'data: {"type":"content_block_stop","index":0}\n\n'
                b"event: message_delta\n"
                b'data: {"type":"message_delta",'
                b'"delta":{"stop_reason":"end_turn"},'
                b'"usage":{"output_tokens":180}}\n\n'
                b"event: message_stop\n"
                b'data: {"type":"message_stop"}\n\n'
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_port}/messages"
        yield endpoint, received
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_stream_response_translates_messages_and_yields_deltas(messages_server):
    endpoint, received = messages_server
    client = Anthropic(
        AnthropicAuth("api-key"),
        {"endpoint": endpoint, "model": "test-model", "max_tokens": 4096},
        "system prompt",
    )
    conversation = [
        {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "output_text", "text": "hello", "annotations": []}
            ],
        },
        {
            "role": "developer",
            "content": [{"type": "input_text", "text": "command output"}],
        },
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
    assert response == {
        "output": [
            {
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "phase": "final",
                "content": [{"type": "output_text", "text": "hello world"}],
            }
        ],
        "usage": {
            "input_tokens": 3000,
            "output_tokens": 180,
            "input_tokens_details": {
                "cached_tokens": 2100,
                "cache_write_tokens": 300,
            },
        },
    }
    assert received["payload"] == {
        "model": "test-model",
        "system": [
            {
                "type": "text",
                "text": "system prompt",
                "cache_control": {"type": "ephemeral"},
            }
        ],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "hello"}],
            },
            {
                "role": "user",
                "content": [{"type": "text", "text": "command output"}],
            },
        ],
        "max_tokens": 4096,
        "stream": True,
    }
    received_headers = received["headers"]
    assert isinstance(received_headers, dict)
    headers = {name.lower(): value for name, value in received_headers.items()}
    assert headers["x-api-key"] == "api-key"
    assert headers["anthropic-version"] == "2023-06-01"
    assert headers["content-type"] == "application/json"
    assert headers["content-encoding"] == "identity"


def test_stream_response_without_api_key_fails_before_request():
    client = Anthropic(
        AnthropicAuth(None),
        {
            "endpoint": "https://api.anthropic.com/v1/messages",
            "model": "test-model",
            "max_tokens": 4096,
        },
        "system prompt",
    )

    with pytest.raises(NotAuthenticated, match="ANTHROPIC_API_KEY"):
        client.stream_response([])


def test_stream_error_fails_visibly(messages_server):
    endpoint, _ = messages_server
    client = Anthropic(
        AnthropicAuth("api-key"),
        {
            "endpoint": endpoint.replace("/messages", "/error"),
            "model": "test-model",
            "max_tokens": 4096,
        },
        "system prompt",
    )

    with pytest.raises(RuntimeError, match="overloaded_error: busy"):
        next(client.stream_response([]))


@pytest.mark.xfail(
    reason="Claude subscription requests require authenticated CLI state",
    strict=True,
)
def test_subscription_request_uses_meridian_session(messages_server):
    endpoint, received = messages_server
    gateway = MeridianEndpoint(endpoint, ["missing-meridian"], 1)
    client = Anthropic(
        ClaudeSubscriptionAuth(["claude"]),
        {"endpoint": "unused", "model": "test-model", "max_tokens": 4096},
        "system prompt",
        session_id="ABCDEFGH",
        gateway=gateway,
    )

    stream = client.stream_response([])
    while True:
        try:
            next(stream)
        except StopIteration:
            break

    received_headers = received["headers"]
    assert isinstance(received_headers, dict)
    headers = {name.lower(): value for name, value in received_headers.items()}
    assert headers["x-api-key"] == "unused"
    assert headers["x-session-affinity"] == "ABCDEFGH"


def test_unhealthy_meridian_is_not_reused(messages_server):
    endpoint, received = messages_server
    received["health_status"] = "unhealthy"
    gateway = MeridianEndpoint(endpoint, ["missing-meridian"], 1)

    with pytest.raises(RuntimeError, match="missing-meridian"):
        gateway.ensure()


def test_subscription_auth_delegates_to_claude_cli(tmp_path):
    calls_path = tmp_path / "calls"
    claude_path = tmp_path / "claude"
    claude_path.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{calls_path}"\n'
        'if [ "$1 $2" = "auth status" ]; then\n'
        '  printf \'{"loggedIn":true,"subscriptionType":"max"}\\n\'\n'
        "fi\n"
    )
    claude_path.chmod(claude_path.stat().st_mode | stat.S_IXUSR)
    auth = ClaudeSubscriptionAuth([str(claude_path)])

    assert auth.is_authenticated
    auth.login(lambda url: None)
    auth.logout()

    assert calls_path.read_text().splitlines() == [
        "auth status",
        "auth login",
        "auth logout",
    ]


def test_anthropic_declares_no_tool_support():
    client = Anthropic(
        AnthropicAuth("api-key"),
        {"endpoint": "https://example.invalid", "model": "m", "max_tokens": 1},
        "system prompt",
    )

    assert client.supports_tools is False


def test_stream_response_rejects_tools():
    client = Anthropic(
        AnthropicAuth("api-key"),
        {"endpoint": "https://example.invalid", "model": "m", "max_tokens": 1},
        "system prompt",
    )

    with pytest.raises(ValueError, match="tools"):
        client.stream_response([], tools=[{"name": "fs"}])
