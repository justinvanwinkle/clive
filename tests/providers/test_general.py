import json
import queue
import socket
import threading
from contextlib import contextmanager
from functools import partial
from http.server import BaseHTTPRequestHandler

import pytest

from clive.configuration import ConfigView
from clive.configuration import load_config
from clive.providers.anthropic import Anthropic
from clive.providers.general import _chat_max_tokens_field
from clive.providers.general import _chat_messages
from clive.providers.general import ApiKeyAuth
from clive.providers.general import ChatCompletionsClient
from clive.providers.general import GeneralProvider
from clive.providers.http import Cancellation
from clive.session.history import message_item
from tests.providers.http_support import http_transport
from tests.providers.http_support import QuietHandler
from tests.providers.http_support import running_server
from tests.providers.http_support import serving_events
from tests.providers.transcript_support import drain
from tests.providers.transcript_support import event
from tests.providers.transcript_support import SHELL_TEXT

RETRY_DELAYS_SECONDS = (0,)


@contextmanager
def configured_provider(protocol, tmp_path, provider_name="custom"):
    requests = queue.Queue()
    bodies = {
        "openai-chat": b'data: {"choices":[],"usage":{}}\n\ndata: [DONE]\n\n',
        "openai-responses": (
            b'data: {"type":"response.completed",'
            b'"response":{"output":[],"usage":{}}}\n\n'
        ),
        "anthropic": (
            b'data: {"type":"message_start","message":{"id":"one",'
            b'"usage":{"input_tokens":0,"output_tokens":0}}}\n\n'
            b'data: {"type":"message_stop"}\n\n'
        ),
    }

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.put((json.loads(body), self.headers))
            self.send_response(200)
            self.send_header("Content-Length", str(len(bodies[protocol])))
            self.send_header("X-RateLimit-Remaining-Tokens", "17")
            self.end_headers()
            self.wfile.write(bodies[protocol])

        def log_message(self, format, *args):
            pass

    with running_server(Handler, timeout=2) as url:
        key_path = tmp_path / "key"
        key_path.write_text("first-key")
        path = tmp_path / "provider.toml"
        path.write_text(
            f'[providers.custom]\nprotocol = "{protocol}"\n'
            f'endpoint = "{url}/stream"\n'
            f"api_key_file = {json.dumps(str(key_path))}\n"
            'model = "first-model"\nreasoning_effort = "medium"\n'
            'headers = { "X-Custom" = "fixed" }\n'
        )
        with load_config(path, workspace=tmp_path) as config:
            implementation = (
                partial(Anthropic, api_version=config.anthropic.api_version)
                if protocol == "anthropic"
                else GeneralProvider
            )
            with implementation(
                ApiKeyAuth("custom", [], str(key_path), {"X-Custom": "fixed"}),
                config.providers.custom,
                "system instruction",
                provider=provider_name,
                transport_options=config.transport.as_dict(),
                retry_delays_seconds=(0,),
                timeout_seconds=2,
            ) as provider:
                yield provider, requests, key_path


@pytest.mark.parametrize(
    "protocol", ["openai-chat", "openai-responses", "anthropic"]
)
def test_general_provider_snapshots_settings_and_refreshes_credentials(
    protocol, tmp_path
):
    with configured_provider(protocol, tmp_path) as (provider, requests, key):
        assert provider.provider == "custom"
        assert provider.provider_limits == {}
        pending = provider.stream_response([], cancel=Cancellation())
        provider.set_model("second-model")
        if protocol == "anthropic":
            assert provider.reasoning_effort is None
            with pytest.raises(ValueError, match="reasoning effort"):
                provider.set_reasoning_effort("high")
        else:
            provider.set_reasoning_effort("high")
            assert provider.reasoning_effort == "high"
        assert provider.model == "second-model"
        list(pending)
        first, first_headers = requests.get(timeout=1)
        key.write_text("second-key")
        list(provider.stream_response([], cancel=Cancellation()))
        second, second_headers = requests.get(timeout=1)
        assert first["model"] == "first-model"
        assert second["model"] == "second-model"
        header = "X-Api-Key" if protocol == "anthropic" else "Authorization"
        prefix = "" if protocol == "anthropic" else "Bearer "
        assert first_headers[header] == f"{prefix}first-key"
        assert second_headers[header] == f"{prefix}second-key"
        assert second_headers["X-Custom"] == "fixed"
        assert "Content-Encoding" not in second_headers
        if protocol == "openai-chat":
            assert first["reasoning_effort"] == "medium"
            assert second["reasoning_effort"] == "high"
            assert second["messages"][0]["content"] == "system instruction"
        elif protocol == "openai-responses":
            assert first["reasoning"]["effort"] == "medium"
            assert second["reasoning"]["effort"] == "high"
            assert second["instructions"] == "system instruction"
        else:
            assert second["system"][0]["text"] == "system instruction"
        limits = provider.provider_limits
        limits.clear()
        assert provider.provider_limits == {
            "x-ratelimit-remaining-tokens": "17"
        }


@pytest.mark.parametrize(
    ("protocol", "field"),
    [
        ("openai-chat", "max_completion_tokens"),
        ("openai-responses", "max_output_tokens"),
    ],
)
def test_general_provider_sends_the_output_token_limit(
    protocol, field, tmp_path
):
    with configured_provider(protocol, tmp_path) as (provider, requests, _key):
        list(provider.stream_response([], cancel=Cancellation(), max_tokens=17))
        payload, _headers = requests.get(timeout=1)

    assert payload[field] == 17


def test_legacy_chat_provider_sends_its_native_output_token_limit(tmp_path):
    with configured_provider("openai-chat", tmp_path, "deepseek") as (
        provider,
        requests,
        _key,
    ):
        list(provider.stream_response([], cancel=Cancellation(), max_tokens=17))
        payload, _headers = requests.get(timeout=1)

    assert payload["max_tokens"] == 17
    assert "max_completion_tokens" not in payload


@pytest.mark.parametrize(
    ("endpoint", "field"),
    [
        ("https://api.deepseek.com/v1", "max_tokens"),
        ("https://api.together.xyz/v1", "max_tokens"),
        ("https://api.meta.ai/v1", "max_completion_tokens"),
        ("https://api.openai.com/v1/deepseek.com", "max_completion_tokens"),
    ],
)
def test_custom_chat_endpoint_selects_its_native_token_field(endpoint, field):
    assert _chat_max_tokens_field("custom", endpoint) == field


def test_chat_completions_streams_text_tools_and_usage():
    received = queue.Queue()
    peer_ports = queue.Queue()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            peer_ports.put(self.client_address[1])
            length = int(self.headers["Content-Length"])
            received.put((
                dict(self.headers),
                json.loads(self.rfile.read(length)),
            ))
            body = (
                b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
                b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
                b'"id":"call-1","function":{"name":"fs",'
                b'"arguments":"{\\"ops\\":"}}]}}]}\n\n'
                b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
                b'"function":{"arguments":"[]}"}}]}}]}\n\n'
                b'data: {"choices":[],"usage":{"prompt_tokens":12,'
                b'"completion_tokens":4,"prompt_tokens_details":'
                b'{"cached_tokens":8}}}\n\n'
                b"data: [DONE]\n\n"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    with (
        running_server(Handler, timeout=2) as url,
        ChatCompletionsClient(
            f"{url}/chat/completions",
            {"Authorization": "Bearer key"},
            retry_delays_seconds=RETRY_DELAYS_SECONDS,
            timeout_seconds=5,
            transport_options=http_transport(),
        ) as client,
    ):
        stream = client.stream_text(
            cancel=Cancellation(),
            model="model",
            input_items=[
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hi"}],
                }
            ],
            instructions="system",
            reasoning_effort="medium",
            tools=[
                {
                    "name": "fs",
                    "description": "files",
                    "parameters": {"type": "object"},
                    "strict": False,
                }
            ],
        )
        deltas = []
        while True:
            try:
                deltas.append(next(stream))
            except StopIteration as done:
                completed = done.value
                break
        _, normal_payload = received.get(timeout=1)
        second_stream = client.stream_text(
            cancel=Cancellation(),
            model="model",
            input_items=[
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "mini prompt"}],
                }
            ],
            instructions="",
            reasoning_effort="high",
        )
        list(second_stream)
        received_headers, second_payload = received.get(timeout=1)

    assert deltas == [
        {"type": "text", "text": "hello"},
        {"type": "content_end"},
    ]
    assert completed["output"][1] == {
        "type": "function_call",
        "call_id": "call-1",
        "name": "fs",
        "arguments": '{"ops":[]}',
    }
    assert completed["usage"]["input_tokens"] == 12
    assert completed["usage"]["input_tokens_details"]["cached_tokens"] == 8
    assert normal_payload["messages"] == [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "hi"},
    ]
    assert normal_payload["tools"][0]["function"]["name"] == "fs"
    assert second_payload["messages"] == [
        {"role": "user", "content": "mini prompt"}
    ]
    assert "tools" not in second_payload
    assert second_payload["reasoning_effort"] == "high"
    headers = {key.lower(): value for key, value in received_headers.items()}
    assert "content-encoding" not in headers
    assert peer_ports.get(timeout=1) == peer_ports.get(timeout=1)
    assert peer_ports.empty()


def test_chat_completions_preserves_raw_reasoning_and_response_text():
    body = (
        event({"choices": [{"delta": {"reasoning_content": "if a < b && c"}}]})
        + event({"choices": [{"delta": {"content": SHELL_TEXT}}]})
        + event({"choices": [], "usage": {}})
        + b"data: [DONE]\n\n"
    )

    with (
        serving_events(body, timeout=2) as url,
        ChatCompletionsClient(
            url,
            {},
            retry_delays_seconds=RETRY_DELAYS_SECONDS,
            timeout_seconds=5,
            transport_options=http_transport(),
        ) as client,
    ):
        chunks, completed = drain(
            client.stream_text(
                cancel=Cancellation(),
                model="model",
                input_items=[],
                instructions="",
                reasoning_effort="medium",
            )
        )

    assert chunks == [
        {"type": "reasoning", "text": "if a < b && c"},
        {"type": "text", "text": SHELL_TEXT},
        {"type": "content_end"},
    ]
    assert completed["output"][0]["content"][0]["text"] == SHELL_TEXT


def test_chat_completions_accepts_canonical_user_message():
    assert _chat_messages([message_item("user", "hello")], "") == [
        {"role": "user", "content": "hello"}
    ]


@pytest.mark.parametrize(
    ("usage", "totals"),
    [
        (None, None),
        ({}, None),
        ({"prompt_tokens": 3}, None),
        ({"prompt_tokens": 0, "completion_tokens": 0}, (0, 0)),
    ],
)
def test_chat_completion_normalizes_optional_usage(usage, totals):
    body = (
        event({
            "choices": [
                {
                    "delta": {"refusal": "Not permitted."},
                    "finish_reason": "content_filter",
                }
            ],
            "usage": usage,
        })
        + b"data: [DONE]\n\n"
    )
    with (
        serving_events(body, timeout=2) as url,
        ChatCompletionsClient(
            url,
            {},
            retry_delays_seconds=(0,),
            timeout_seconds=5,
            transport_options=http_transport(),
        ) as client,
    ):
        _events, completed = drain(
            client.stream_text(
                cancel=Cancellation(),
                model="model",
                input_items=[],
                instructions="",
                reasoning_effort=None,
            )
        )

    assert completed["outcome"] == "refused"
    assert completed["refusal"] == "Not permitted."
    if totals is None:
        assert completed["usage"] is None
    else:
        assert (
            completed["usage"]["input_tokens"],
            completed["usage"]["output_tokens"],
        ) == totals


def test_xai_reasoning_effort_follows_selected_model(tmp_path):
    requests = queue.Queue()
    body = b'data: {"choices":[],"usage":{}}\n\ndata: [DONE]\n\n'

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            requests.put(json.loads(self.rfile.read(length)))
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    with running_server(Handler, timeout=2) as url:
        key_path = tmp_path / "key"
        key_path.write_text("test-key")
        path = tmp_path / "provider.toml"
        path.write_text(
            '[xai]\nauthentication = "api_key"\n'
            f'endpoint = "{url}/chat/completions"\n'
            'model = "grok-build-0.1"\nreasoning_effort = "medium"\n'
        )
        with load_config(path, workspace=tmp_path) as config:
            with GeneralProvider(
                ApiKeyAuth("xai", [], str(key_path)),
                ConfigView({
                    **config.xai.as_dict(),
                    "protocol": "openai-chat",
                    "headers": {},
                }),
                "",
                provider="xai",
                retry_delays_seconds=(0,),
                timeout_seconds=2,
                transport_options=http_transport(),
            ) as provider:
                list(provider.stream_response([], cancel=Cancellation()))
                assert "reasoning_effort" not in requests.get(timeout=1)
                provider.set_model("grok-4.7")
                provider.set_reasoning_effort("none")
                with pytest.raises(ValueError, match="none"):
                    list(provider.stream_response([], cancel=Cancellation()))
                provider.set_reasoning_effort("xhigh")
                list(provider.stream_response([], cancel=Cancellation()))
                assert requests.get(timeout=1)["reasoning_effort"] == "xhigh"


def test_chat_groups_parallel_calls_before_their_results():
    items = [message_item("assistant", "Checking both files.")]
    items.extend(
        {
            "type": "function_call",
            "call_id": name,
            "name": "fs",
            "arguments": "{}",
        }
        for name in ("first", "second")
    )
    items.extend(
        {"type": "function_call_output", "call_id": name, "output": name}
        for name in ("first", "second")
    )
    items.append(message_item("assistant", "Done."))

    assert _chat_messages(items, "") == [
        {
            "role": "assistant",
            "content": "Checking both files.",
            "tool_calls": [
                {
                    "id": "first",
                    "type": "function",
                    "function": {"name": "fs", "arguments": "{}"},
                },
                {
                    "id": "second",
                    "type": "function",
                    "function": {"name": "fs", "arguments": "{}"},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "first", "content": "first"},
        {"role": "tool", "tool_call_id": "second", "content": "second"},
        {"role": "assistant", "content": "Done."},
    ]


def test_chat_client_discards_remotely_closed_idle_connection():
    peer_ports = []
    recorded = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            with recorded:
                peer_ports.append(self.client_address[1])
                first_request = len(peer_ports) == 1
            self.rfile.read(int(self.headers["Content-Length"]))
            body = (
                b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
                b'data: {"choices":[],"usage":{}}\n\n'
                b"data: [DONE]\n\n"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            if first_request:
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()

        def log_message(self, format, *args):
            pass

    with (
        running_server(Handler, timeout=2) as url,
        ChatCompletionsClient(
            f"{url}/chat/completions",
            {},
            retry_delays_seconds=RETRY_DELAYS_SECONDS,
            timeout_seconds=5,
            transport_options=http_transport(),
        ) as client,
    ):
        for _ in range(2):
            stream = client.stream_text(
                cancel=Cancellation(),
                model="model",
                input_items=[],
                instructions="",
                reasoning_effort="medium",
            )
            assert list(stream) == [
                {"type": "text", "text": "ok"},
                {"type": "content_end"},
            ]
    assert len(peer_ports) == 2
    assert len(set(peer_ports)) == 2


def test_api_key_auth_prefers_environment_then_file(tmp_path, monkeypatch):
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
    path = tmp_path / "key"
    path.write_text("file-key\n")
    auth = ApiKeyAuth("custom", ["CUSTOM_API_KEY"], str(path))

    assert auth.valid_api_key() == "file-key"
    monkeypatch.setenv("CUSTOM_API_KEY", "environment-key")
    assert auth.valid_api_key() == "environment-key"


def test_api_key_auth_prefers_environment_then_inline_then_file(
    tmp_path, monkeypatch
):
    path = tmp_path / "key"
    path.write_text("file-key\n")
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
    auth = ApiKeyAuth(
        "custom", ["CUSTOM_API_KEY"], str(path), api_key="inline-key"
    )
    assert auth.is_authenticated
    assert auth.valid_api_key() == "inline-key"
    assert auth.request_headers()["x-api-key"] == "inline-key"
    monkeypatch.setenv("CUSTOM_API_KEY", "environment-key")
    assert auth.valid_api_key() == "environment-key"


def test_api_key_auth_reads_a_nested_json_field(tmp_path):
    path = tmp_path / "auth.json"
    path.write_text('{"custom":{"key":"secret"}}\n')
    auth = ApiKeyAuth("custom", [], str(path), json_path=["custom", "key"])

    assert auth.valid_api_key() == "secret"


def capturing_handler(body, requests):
    class Handler(QuietHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            payload = json.loads(self.read_body())
            requests.put((payload, dict(self.headers)))
            self.send_body(body)

    return Handler


@pytest.mark.parametrize("protocol", ["openai-chat", "openai-responses"])
def test_general_provider_routes_session_affinity_and_prompt_cache_key(
    protocol, tmp_path
):
    requests = queue.Queue()
    body = (
        b'data: {"choices":[],"usage":{}}\n\ndata: [DONE]\n\n'
        if protocol == "openai-chat"
        else (
            b'data: {"type":"response.completed",'
            b'"response":{"output":[],"usage":{}}}\n\n'
        )
    )

    with running_server(capturing_handler(body, requests), timeout=2) as url:
        key_path = tmp_path / "key"
        key_path.write_text("test-key")
        path = tmp_path / "provider.toml"
        path.write_text(
            f'[providers.custom]\nprotocol = "{protocol}"\n'
            f'endpoint = "{url}/stream"\n'
            f"api_key_file = {json.dumps(str(key_path))}\n"
            'model = "test-model"\nreasoning_effort = "medium"\n'
        )
        with load_config(path, workspace=tmp_path) as config:
            with GeneralProvider(
                ApiKeyAuth("custom", [], str(key_path)),
                config.providers.custom,
                "system instruction",
                "session-cache-id-123",
                provider="custom",
                retry_delays_seconds=(0,),
                timeout_seconds=2,
                transport_options=http_transport(),
            ) as provider:
                list(provider.stream_response([], cancel=Cancellation()))
                payload, headers = requests.get(timeout=1)
                assert headers["session-id"] == "session-cache-id-123"
                if protocol == "openai-responses":
                    assert payload["prompt_cache_key"] == "session-cache-id-123"
                else:
                    assert "prompt_cache_key" not in payload


@pytest.mark.parametrize("protocol", ["openai-chat", "openai-responses"])
def test_meta_provider_uses_stable_prefix_cache_key_and_retention(
    protocol, tmp_path
):
    requests = queue.Queue()
    body = (
        b'data: {"choices":[],"usage":{}}\n\ndata: [DONE]\n\n'
        if protocol == "openai-chat"
        else (
            b'data: {"type":"response.completed",'
            b'"response":{"output":[],"usage":{}}}\n\n'
        )
    )

    tool = {
        "type": "function",
        "name": "example",
        "parameters": {"type": "object", "properties": {}},
    }
    with running_server(capturing_handler(body, requests), timeout=2) as url:
        key_path = tmp_path / "key"
        key_path.write_text("test-key")
        config = ConfigView({
            "protocol": protocol,
            "endpoint": f"{url}/stream",
            "model": "muse-wonder-1.0",
            "reasoning_effort": "high",
            "headers": {},
            "prompt_cache_retention": "24h",
        })
        with GeneralProvider(
            ApiKeyAuth("meta", [], str(key_path)),
            config,
            "system instruction",
            "session-cache-id-123",
            provider="meta",
            retry_delays_seconds=(0,),
            timeout_seconds=2,
            transport_options=http_transport(),
        ) as provider:
            list(
                provider.stream_response(
                    [], cancel=Cancellation(), tools=[tool]
                )
            )
            first, first_headers = requests.get(timeout=1)
            list(
                provider.stream_response(
                    [], cancel=Cancellation(), tools=[tool]
                )
            )
            second, _ = requests.get(timeout=1)
            list(
                provider.stream_response(
                    [],
                    cancel=Cancellation(),
                    tools=[tool],
                    instructions="changed instruction",
                )
            )
            third, _ = requests.get(timeout=1)
            provider.set_model("muse-wonder-full-1.0")
            list(
                provider.stream_response(
                    [], cancel=Cancellation(), tools=[tool]
                )
            )
            changed_model, _ = requests.get(timeout=1)
            provider.set_model("muse-wonder-1.0")
            list(provider.stream_response([], cancel=Cancellation(), tools=[]))
            changed_tools, _ = requests.get(timeout=1)
        with GeneralProvider(
            ApiKeyAuth("meta", [], str(key_path)),
            config,
            "system instruction",
            "another-session-id",
            provider="meta",
            retry_delays_seconds=(0,),
            timeout_seconds=2,
            transport_options=http_transport(),
        ) as sibling:
            list(
                sibling.stream_response(
                    [],
                    cancel=Cancellation(),
                    tools=[tool],
                    instructions="different baseline nonce",
                )
            )
            sibling_payload, _ = requests.get(timeout=1)
    assert first["prompt_cache_key"].startswith("clive-meta-")
    assert first["prompt_cache_key"] != "session-cache-id-123"
    assert second["prompt_cache_key"] == first["prompt_cache_key"]
    assert third["prompt_cache_key"] == first["prompt_cache_key"]
    assert sibling_payload["prompt_cache_key"] == first["prompt_cache_key"]
    assert changed_model["prompt_cache_key"] != first["prompt_cache_key"]
    assert changed_tools["prompt_cache_key"] != first["prompt_cache_key"]
    if protocol == "openai-responses":
        assert third["instructions"].endswith("changed instruction")
        assert sibling_payload["instructions"].endswith(
            "different baseline nonce"
        )
        assert first["prompt_cache_retention"] == "24h"
    else:
        assert third["messages"][0]["content"].endswith("changed instruction")
        assert sibling_payload["messages"][0]["content"].endswith(
            "different baseline nonce"
        )
        assert "prompt_cache_retention" not in first
    assert "session-id" not in first_headers


def test_meta_provider_rejects_unknown_prompt_cache_retention(tmp_path):
    config = ConfigView({
        "protocol": "openai-responses",
        "endpoint": "http://127.0.0.1/stream",
        "model": "muse-wonder-1.0",
        "reasoning_effort": "high",
        "headers": {},
        "prompt_cache_retention": "7d",
    })
    with pytest.raises(ValueError, match="prompt_cache_retention"):
        GeneralProvider(
            ApiKeyAuth("meta", [], str(tmp_path / "key")),
            config,
            "system instruction",
            provider="meta",
            retry_delays_seconds=(0,),
            timeout_seconds=2,
            transport_options=http_transport(),
        )


def test_general_provider_omits_affinity_header_when_cache_key_absent(tmp_path):
    requests = queue.Queue()
    body = b'data: {"choices":[],"usage":{}}\n\ndata: [DONE]\n\n'

    with running_server(capturing_handler(body, requests), timeout=2) as url:
        key_path = tmp_path / "key"
        key_path.write_text("test-key")
        path = tmp_path / "provider.toml"
        path.write_text(
            '[providers.custom]\nprotocol = "openai-chat"\n'
            f'endpoint = "{url}/stream"\n'
            f"api_key_file = {json.dumps(str(key_path))}\n"
            'model = "test-model"\nreasoning_effort = "medium"\n'
        )
        with load_config(path, workspace=tmp_path) as config:
            with GeneralProvider(
                ApiKeyAuth("custom", [], str(key_path)),
                config.providers.custom,
                "system instruction",
                provider="custom",
                retry_delays_seconds=(0,),
                timeout_seconds=2,
                transport_options=http_transport(),
            ) as provider:
                list(provider.stream_response([], cancel=Cancellation()))
                payload, headers = requests.get(timeout=1)
                assert "session-id" not in headers
                assert "prompt_cache_key" not in payload
