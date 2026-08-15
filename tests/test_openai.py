import json
import threading
from compression import zstd
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

import pytest

from clive.codex import Codex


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
            body = (
                b'data: {"type":"response.output_text.delta",'
                b'"delta":"hello"}\n\n'
                b'data: {"type":"response.output_text.delta",'
                b'"delta":" world"}\n\n'
                b'data: {"type":"response.completed","response":{"usage":'
                b'{"input_tokens":2600,"output_tokens":180,'
                b'"input_tokens_details":{"cached_tokens":2000,'
                b'"cache_write_tokens":400}}}}\n\n'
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

    stream = client.stream_response("hello?")
    deltas = []
    while True:
        try:
            deltas.append(next(stream))
        except StopIteration as completed:
            usage = completed.value
            break

    assert deltas == ["hello", " world"]
    assert usage == {
        "input_tokens": 2600,
        "output_tokens": 180,
        "input_tokens_details": {
            "cached_tokens": 2000,
            "cache_write_tokens": 400,
        },
    }
    assert received["payload"] == {
        "model": "test-model",
        "instructions": "system prompt",
        "prompt_cache_key": "ABCDEFGH",
        "reasoning": {"effort": "medium"},
        "input": [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": "hello?"}],
            }
        ],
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
