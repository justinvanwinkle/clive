import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler

import pytest

from clive import app
from clive.configuration import load_config
from clive.providers import anthropic
from clive.providers import general
from clive.providers import http
from clive.providers import openai
from clive.providers.http import Cancellation
from tests.providers.http_support import http_transport
from tests.providers.http_support import running_server


@pytest.mark.parametrize("override", [None, 17])
def test_stream_socket_timeout_comes_from_configuration(tmp_path, override):
    path = tmp_path / "clive.toml"
    path.write_text(
        ""
        if override is None
        else f"[http]\nstream_socket_timeout_seconds = {override}\n"
    )
    with load_config(path, workspace=tmp_path) as config:
        assert config.http.stream_socket_timeout_seconds == (
            300 if override is None else 17
        )


@pytest.mark.parametrize(
    "value", ["0", "-1", "true", '"slow"', "1.5", "nan", "inf"]
)
def test_invalid_stream_socket_timeout_is_rejected(tmp_path, value):
    path = tmp_path / "clive.toml"
    path.write_text(f"[http]\nstream_socket_timeout_seconds = {value}\n")
    with pytest.raises((ValueError, TypeError), match="stream_socket_timeout"):
        load_config(path, workspace=tmp_path)


class RecordedTimeout(Exception):
    def __init__(self, timeout):
        self.timeout = timeout


class RecordingTransport:
    def __init__(self, *_args, **_kwargs):
        pass

    def open(self, *, payload, headers, timeout, cancel):
        raise RecordedTimeout(timeout)

    def close(self):
        pass


class FakeCredentials:
    def __init__(self, access_token="test", account_id="test"):
        self.access_token = access_token
        self.account_id = account_id


class Auth:
    def __init__(self, *_args, **_kwargs):
        pass

    def request_headers(self):
        return {}

    def valid_credentials(self):
        return FakeCredentials()


class RecordingSubscriptionClient:
    def __init__(self, *_args, timeout_seconds, **_kwargs):
        self._timeout_seconds = timeout_seconds

    @property
    def provider_limits(self):
        return {}

    def close(self):
        pass

    def stream_text(self, **_kwargs):
        raise RecordedTimeout(self._timeout_seconds)


@pytest.mark.parametrize("override", [None, 17])
@pytest.mark.parametrize(
    "case",
    [
        "codex",
        "api_key",
        "subscription",
        "openai-chat",
        "openai-responses",
        "anthropic",
    ],
)
def test_configured_timeout_reaches_every_provider_transport(
    tmp_path, monkeypatch, override, case
):
    monkeypatch.setattr(http, "PersistentJsonStreamClient", RecordingTransport)
    monkeypatch.setattr(app, "CodexAuth", Auth)
    monkeypatch.setattr(app, "ClaudeSubscriptionAuth", Auth)
    monkeypatch.setattr(
        app, "claude_subscription_client", RecordingSubscriptionClient
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("TIMEOUT_TEST_KEY", "test")
    # This test intercepts HTTP opens, not the WebSocket transport.
    settings = '[transport]\nmode = "http"\n'
    if override is not None:
        settings += f"[http]\nstream_socket_timeout_seconds = {override}\n"
    if case in {"api_key", "subscription"}:
        provider = "anthropic"
        settings += f'[anthropic]\nauthentication = "{case}"\n'
    elif case == "codex":
        provider = "codex"
    else:
        provider = "timeout_test"
        settings += (
            f'[providers.timeout_test]\nprotocol = "{case}"\n'
            'endpoint = "http://127.0.0.1/test"\nmodel = "test"\n'
            'api_key_env = ["TIMEOUT_TEST_KEY"]\n'
        )
    path = tmp_path / "clive.toml"
    path.write_text(settings)
    with load_config(path, workspace=tmp_path) as config:
        owner = app._create_provider(config, provider)
        with owner.client(system_prompt="") as client:
            for _attempt in range(2):
                with pytest.raises(RecordedTimeout) as received:
                    next(client.stream_response([], cancel=Cancellation()))
                expected = 300 if override is None else 17
                assert received.value.timeout == expected


def _receive(stream):
    try:
        return next(stream)
    except Exception as error:
        return error


@pytest.mark.parametrize("protocol", ["responses", "chat", "messages"])
def test_socket_timeout_interrupts_a_stalled_stream(protocol):
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            release.wait(timeout=5)

        def log_message(self, format, *args):
            pass

    clients = {
        "responses": openai.ResponsesClient,
        "chat": general.ChatCompletionsClient,
        "messages": anthropic.MessagesClient,
    }
    arguments = {
        "responses": {
            "input_items": [],
            "instructions": "",
            "reasoning_effort": "medium",
        },
        "chat": {
            "input_items": [],
            "instructions": "",
            "reasoning_effort": "medium",
        },
        "messages": {"messages": [], "system_prompt": "", "max_tokens": 1},
    }
    with (
        running_server(Handler, timeout=2) as url,
        closing(
            clients[protocol](
                f"{url}/",
                {},
                retry_delays_seconds=(0,),
                timeout_seconds=0.25,
                transport_options=http_transport(),
            )
        ) as client,
    ):
        with ThreadPoolExecutor(max_workers=1) as requests:
            pending = requests.submit(
                _receive,
                client.stream_text(
                    cancel=Cancellation(), model="test", **arguments[protocol]
                ),
            )
            try:
                error = pending.result(timeout=3)
            finally:
                release.set()
            assert isinstance(error, TimeoutError)
