import json
import threading
from compression import zstd
from http.server import BaseHTTPRequestHandler
from queue import Queue

import pytest

from clive import app
from clive.configuration import load_config
from clive.providers.codex import Codex
from clive.providers.http import Cancellation
from tests.providers.http_support import running_server
from tests.providers.websocket_server import serve


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("mode", '"invalid"'),
        ("websocket_compression", "1"),
        ("http_compression", '"yes"'),
        ("websocket_compression_level", "10"),
        ("websocket_compression_level", "-1"),
        ("http_compression_level", "23"),
        ("http_compression_level", "-131073"),
        ("websocket_compression_level", "true"),
        ("websocket_connect_timeout_seconds", "nan"),
        ("websocket_close_timeout_seconds", "0"),
        ("websocket_max_age_seconds", "inf"),
        ("websocket_max_message_bytes", "1.5"),
    ],
)
def test_invalid_transport_configuration_is_rejected(tmp_path, key, value):
    path = tmp_path / "clive.toml"
    path.write_text(f"[transport]\n{key} = {value}\n")
    with pytest.raises((ValueError, TypeError), match=key):
        load_config(path, workspace=tmp_path)


def test_transport_configuration_accepts_codec_boundaries(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        '[transport]\nmode = "http"\n'
        "websocket_compression_level = 0\n"
        "http_compression_level = -131072\n"
        "websocket_connect_timeout_seconds = 0.5\n"
    )
    with load_config(path, workspace=tmp_path) as config:
        assert config.transport.websocket_compression_level == 0
        assert config.transport.http_compression_level == -131072
        assert config.transport.websocket_connect_timeout_seconds == 0.5


@pytest.mark.parametrize("protocol", ["openai-chat", "anthropic"])
def test_websocket_capability_requires_responses_protocol(tmp_path, protocol):
    path = tmp_path / "clive.toml"
    path.write_text(
        f'[providers.example]\nprotocol = "{protocol}"\n'
        'endpoint = "https://example.invalid/"\nmodel = "test"\n'
        'api_key = "test"\nwebsocket = true\n'
    )
    with pytest.raises(ValueError, match="websocket"):
        load_config(path, workspace=tmp_path)


class CodexCredentials:
    access_token = "local-test"
    account_id = "local-test"


class CodexAuth:
    def valid_credentials(self):
        return CodexCredentials()


def completed_response(stream):
    while True:
        try:
            next(stream)
        except StopIteration as result:
            return result.value


@pytest.mark.parametrize("compression", [True, False])
@pytest.mark.parametrize(
    "protocol", ["codex", "openai-responses", "openai-chat", "anthropic"]
)
def test_http_compression_option_reaches_provider_requests(
    tmp_path, compression, protocol
):
    received = Queue()
    if protocol == "anthropic":
        events = [
            {
                "type": "message_start",
                "message": {"id": "test", "usage": {"input_tokens": 1}},
            },
            {"type": "message_delta", "usage": {"output_tokens": 0}},
            {"type": "message_stop"},
        ]
    elif protocol == "openai-chat":
        events = [
            {
                "choices": [],
                "usage": {"prompt_tokens": 1, "completion_tokens": 0},
            }
        ]
    else:
        events = [
            {
                "type": "response.completed",
                "response": {
                    "output": [],
                    "usage": {"input_tokens": 1, "output_tokens": 0},
                },
            }
        ]
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    if protocol == "openai-chat":
        body += "data: [DONE]\n\n"
    response_body = body.encode()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            encoding = self.headers.get("Content-Encoding", "identity")
            decoded = zstd.decompress(body) if encoding == "zstd" else body
            received.put((encoding, self.headers["Accept-Encoding"], decoded))
            self.send_response(200)
            self.send_header("Content-Length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)

        def log_message(self, format, *args):
            pass

    path = tmp_path / "clive.toml"
    with running_server(Handler, timeout=3) as url:
        general_protocol = (
            "openai-responses" if protocol == "codex" else protocol
        )
        path.write_text(
            '[transport]\nmode = "http"\n'
            f"http_compression = {str(compression).lower()}\n"
            f'[codex]\nendpoint = "{url}/responses"\n'
            f'[anthropic]\nendpoint = "{url}/messages"\n'
            f'[providers.example]\nprotocol = "{general_protocol}"\n'
            f'endpoint = "{url}/responses"\nmodel = "test"\n'
            'api_key = "local-test"\n'
        )
        with load_config(path, workspace=tmp_path) as config:
            options = {
                "retry_delays_seconds": (0,),
                "timeout_seconds": 2,
                "transport_options": config.transport.as_dict(),
            }
            if protocol == "codex":
                client = Codex(CodexAuth(), config.codex, "", "test", **options)
            else:
                client = app._create_model_client(
                    config,
                    provider="example",
                    system_prompt="",
                    model=None,
                    prompt_cache_key=None,
                    owner=None,
                    recorder=None,
                )
            with client:
                response = completed_response(
                    client.stream_response([], cancel=Cancellation())
                )
                assert response["usage"]["input_tokens"] == 1
        encoding, accepted, decoded = received.get(timeout=2)
        assert encoding == (
            "zstd" if compression and protocol == "codex" else "identity"
        )
        if not compression:
            assert accepted == "identity"
        assert json.loads(decoded)["model"]


def test_declared_websocket_capability_reaches_the_provider_transport(tmp_path):
    received = Queue()

    def handle(connection):
        received.put(json.loads(connection.recv(timeout=2)))
        connection.send(
            json.dumps({
                "type": "response.created",
                "response": {"id": "local-response"},
            })
        )
        connection.send(
            json.dumps({
                "type": "response.completed",
                "response": {
                    "id": "local-response",
                    "output": [],
                    "usage": {"input_tokens": 1, "output_tokens": 0},
                },
            })
        )

    with serve(
        handle, "127.0.0.1", 0, open_timeout=2, close_timeout=2
    ) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            port = server.socket.getsockname()[1]
            path = tmp_path / "clive.toml"
            path.write_text(
                '[transport]\nmode = "websocket"\n'
                '[providers.example]\nprotocol = "openai-responses"\n'
                f'endpoint = "http://127.0.0.1:{port}/responses"\n'
                'model = "test"\napi_key = "local-test"\nwebsocket = true\n'
            )
            with (
                load_config(path, workspace=tmp_path) as config,
                app._create_model_client(
                    config,
                    provider="example",
                    system_prompt="",
                    model=None,
                    prompt_cache_key=None,
                    owner=None,
                    recorder=None,
                ) as client,
            ):
                response = completed_response(
                    client.stream_response([], cancel=Cancellation())
                )
                assert response["usage"]["input_tokens"] == 1
            assert received.get(timeout=2)["type"] == "response.create"
        finally:
            server.shutdown()
            worker.join(timeout=3)
            assert not worker.is_alive()
