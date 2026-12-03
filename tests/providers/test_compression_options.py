import json
import queue
import tomllib
from compression import zstd
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from clive.providers.http import Cancellation
from clive.providers.openai import ResponsesClient
from tests.providers.http_support import running_server
from tests.providers.transcript_support import drain


@pytest.mark.parametrize(
    ("enabled", "level"), [(True, 1), (True, 9), (False, 9)]
)
def test_http_compression_setting_controls_outgoing_bytes(enabled, level):
    received = queue.Queue()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.put((
                dict(self.headers),
                self.rfile.read(int(self.headers["Content-Length"])),
            ))
            body = (
                b'data: {"type":"response.completed","response":'
                b'{"id":"r","output":[],"usage":null}}\n\n'
            )
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    defaults = Path(__file__).parents[2] / "clive/default.toml"
    options = {
        **tomllib.loads(defaults.read_text())["transport"],
        "mode": "http",
        "http_compression": enabled,
        "http_compression_level": level,
    }
    with (
        running_server(Handler, timeout=3) as endpoint,
        ResponsesClient(
            endpoint,
            {"Accept-Encoding": "zstd"},
            retry_delays_seconds=(0,),
            timeout_seconds=3,
            transport_options=options,
        ) as client,
    ):
        drain(
            client.stream_text(
                cancel=Cancellation(),
                model="test",
                instructions="",
                reasoning_effort="low",
                input_items=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": "repeated text " * 500,
                            }
                        ],
                    }
                ],
            )
        )
    raw_headers, body = received.get(timeout=1)
    headers = {key.lower(): value for key, value in raw_headers.items()}
    if enabled:
        uncompressed = zstd.decompress(body)
        assert body == zstd.compress(uncompressed, level=level)
        assert headers["content-encoding"] == "zstd"
        assert headers["accept-encoding"] == "zstd"
    else:
        uncompressed = body
        assert "content-encoding" not in headers
        assert headers["accept-encoding"] == "identity"
    assert json.loads(uncompressed)["model"] == "test"
