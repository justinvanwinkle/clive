import json
import queue
from compression import zstd
from contextlib import contextmanager
from functools import partial
from http.server import BaseHTTPRequestHandler

import pytest

from clive.providers.anthropic import Anthropic
from clive.providers.anthropic import AnthropicAuth
from clive.providers.anthropic import MessagesClient
from clive.providers.client import LLMClient
from clive.providers.codex import Codex
from clive.providers.general import ChatCompletionsClient
from clive.providers.general import GeneralProvider
from clive.providers.http import Cancellation
from clive.providers.openai import ResponsesClient
from tests.providers.http_support import http_transport
from tests.providers.http_support import running_server
from tests.providers.http_support import unused_fork


def schema_format():
    return {
        "type": "json_schema",
        "name": "clive_response",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"value": {"type": "integer"}},
            "required": ["value"],
            "additionalProperties": False,
        },
    }


def event(value):
    return f"data: {json.dumps(value)}\n\n".encode()


def response_body(protocol, *, reason=None, refusal=False):
    text = '{"value":1}'
    if protocol == "responses":
        content = (
            {"type": "refusal", "refusal": "declined"}
            if refusal
            else {"type": "output_text", "text": text}
        )
        item = {"type": "message", "role": "assistant", "content": [content]}
        return event({
            "type": "response.output_item.done",
            "item": item,
        }) + event({
            "type": "response.completed",
            "response": {
                "status": reason or "completed",
                "output": [item],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        })
    if protocol == "chat":
        delta = {"refusal": "declined"} if refusal else {"content": text}
        return (
            event({
                "choices": [{"delta": delta, "finish_reason": reason or "stop"}]
            })
            + b"data: [DONE]\n\n"
        )
    return b"".join((
        event({
            "type": "message_start",
            "message": {"id": "m", "usage": {"input_tokens": 1}},
        }),
        event({
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": text},
        }),
        event({
            "type": "message_delta",
            "delta": {"stop_reason": reason or "end_turn"},
            "usage": {"output_tokens": 1},
        }),
        event({"type": "message_stop"}),
    ))


@contextmanager
def serving(body):
    received = queue.Queue()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "zstd":
                data = zstd.decompress(data)
            received.put(json.loads(data))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    with running_server(Handler, timeout=2) as url:
        yield url, received


@contextmanager
def protocol_client(protocol, endpoint):
    kind = {
        "responses": ResponsesClient,
        "chat": ChatCompletionsClient,
        "anthropic": MessagesClient,
    }[protocol]
    client = kind(
        endpoint,
        {},
        retry_delays_seconds=(0,),
        timeout_seconds=2,
        transport_options=http_transport(),
    )
    try:
        yield client
    finally:
        client.close()


def stream(client, protocol, response_format):
    if protocol == "anthropic":
        return client.stream_text(
            cancel=Cancellation(),
            model="test",
            messages=[],
            system_prompt="Return JSON.",
            max_tokens=100,
            response_format=response_format,
        )
    return client.stream_text(
        cancel=Cancellation(),
        model="test",
        input_items=[],
        instructions="Return JSON.",
        reasoning_effort="low",
        response_format=response_format,
    )


def completed(generator):
    while True:
        try:
            next(generator)
        except StopIteration as stopped:
            return stopped.value


def assert_native_schema(payload, protocol):
    requested = schema_format()
    if protocol == "responses":
        assert payload["text"]["format"] == requested
    elif protocol == "chat":
        assert payload["response_format"] == {
            "type": "json_schema",
            "json_schema": {
                "name": "clive_response",
                "strict": True,
                "schema": requested["schema"],
            },
        }
    else:
        assert payload["output_config"] == {
            "format": {"type": "json_schema", "schema": requested["schema"]}
        }


@pytest.mark.parametrize("protocol", ["responses", "chat", "anthropic"])
def test_schema_is_sent_through_native_api_field(protocol):
    requested = schema_format()
    with serving(response_body(protocol)) as (endpoint, received):
        with protocol_client(protocol, endpoint) as client:
            result = completed(stream(client, protocol, requested))
        payload = received.get(timeout=1)
    assert_native_schema(payload, protocol)
    assert result["output"][0]["content"][0]["text"] == '{"value":1}'
    assert requested == schema_format()


@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_json_object_uses_native_mode(protocol):
    with serving(response_body(protocol)) as (endpoint, received):
        with protocol_client(protocol, endpoint) as client:
            completed(stream(client, protocol, {"type": "json_object"}))
        payload = received.get(timeout=1)
    if protocol == "responses":
        assert payload["text"]["format"] == {"type": "json_object"}
    else:
        assert payload["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize(
    ("protocol", "reason", "refusal"),
    [
        ("responses", "incomplete", False),
        ("responses", "completed", True),
        ("chat", "length", False),
        ("chat", "content_filter", False),
        ("chat", "stop", True),
        ("anthropic", "max_tokens", False),
        ("anthropic", "refusal", False),
        ("anthropic", "pause_turn", False),
    ],
)
def test_refused_or_incomplete_structured_response_is_not_success(
    protocol, reason, refusal
):
    body = response_body(protocol, reason=reason, refusal=refusal)
    with serving(body) as (endpoint, _received):
        with protocol_client(protocol, endpoint) as client:
            with pytest.raises(RuntimeError, match="structured"):
                completed(stream(client, protocol, schema_format()))


def test_anthropic_plain_json_mode_rejected_before_authentication():
    with Anthropic(
        AnthropicAuth(None),
        {"model": "claude-sonnet-4-6", "endpoint": "https://unused"},
        "",
        api_version="test",
        retry_delays_seconds=(0,),
        timeout_seconds=2,
        transport_options=http_transport(),
    ) as implementation:
        client = LLMClient(
            implementation,
            lambda: (),
            fork=unused_fork,
            context_window=lambda _provider, _model: 4096,
            effort_options=lambda _model: ("medium",),
        )
        with pytest.raises(ValueError, match="schema"):
            client.validate_response_format({"type": "json_object"})


@pytest.mark.parametrize(
    "response_format",
    [
        {},
        "json",
        {"type": "text"},
        {"type": "json_schema", "schema": {}},
        {"type": "json_object", "schema": {}},
    ],
)
def test_invalid_format_fails_before_network(response_format):
    with Codex(
        CodexAuth(),
        {
            "model": "test",
            "endpoint": "http://localhost:1",
            "originator": "test",
            "responses_beta": "response-test",
            "reasoning_effort": "low",
        },
        "",
        None,
        retry_delays_seconds=(0,),
        timeout_seconds=1,
        transport_options=http_transport(),
    ) as client:
        with pytest.raises(ValueError, match="format"):
            completed(
                client.stream_response(
                    [], cancel=Cancellation(), response_format=response_format
                )
            )


class Credentials:
    access_token = "token"
    account_id = "account"


class CodexAuth:
    def valid_credentials(self):
        return Credentials()


def test_codex_and_llm_client_forward_schema_without_state_leak():
    with serving(response_body("responses")) as (endpoint, received):
        with Codex(
            CodexAuth(),
            {
                "model": "test",
                "endpoint": endpoint,
                "originator": "test",
                "responses_beta": "response-test",
                "reasoning_effort": "low",
            },
            "Return JSON.",
            "cache-key",
            retry_delays_seconds=(0,),
            timeout_seconds=2,
            transport_options=http_transport(),
        ) as implementation:
            client = LLMClient(
                implementation,
                lambda: (),
                fork=unused_fork,
                context_window=lambda _provider, _model: 4096,
                effort_options=lambda _model: ("medium",),
            )
            requested = schema_format()
            client.validate_response_format(requested)
            completed(
                client.stream_response(
                    [], cancel=Cancellation(), response_format=requested
                )
            )
            completed(client.stream_response([], cancel=Cancellation()))
        assert received.get(timeout=1)["text"]["format"] == requested
        assert "text" not in received.get(timeout=1)


class KeyAuth:
    def valid_api_key(self):
        return "test-key"

    def request_headers(self):
        return {"x-api-key": "test-key"}


class Headers:
    def as_dict(self):
        return {}


@pytest.mark.parametrize("protocol", ["responses", "chat", "anthropic"])
def test_provider_adapter_forwards_schema(protocol):
    with serving(response_body(protocol)) as (endpoint, received):
        config = {
            "protocol": "openai-chat" if protocol == "chat" else "openai",
            "model": "test",
            "endpoint": endpoint,
            "reasoning_effort": "low",
            "headers": Headers(),
            "max_tokens": 100,
        }
        kind = (
            partial(Anthropic, api_version="test")
            if protocol == "anthropic"
            else GeneralProvider
        )
        with kind(
            KeyAuth(),
            config,
            "Return JSON.",
            provider="test",
            retry_delays_seconds=(0,),
            timeout_seconds=2,
            transport_options=http_transport(),
        ) as provider:
            client = LLMClient(
                provider,
                lambda: (),
                fork=unused_fork,
                context_window=lambda _provider, _model: 4096,
                effort_options=lambda _model: ("medium",),
            )
            completed(
                client.stream_response(
                    [], cancel=Cancellation(), response_format=schema_format()
                )
            )
        payload = received.get(timeout=1)
    assert_native_schema(payload, protocol)


@pytest.mark.parametrize("protocol", ["responses", "chat", "anthropic"])
def test_structured_output_allows_intermediate_tool_response(protocol):
    call = {
        "type": "function_call",
        "call_id": "call-1",
        "name": "lookup",
        "arguments": "{}",
    }
    if protocol == "responses":
        body = event({"type": "response.output_item.done", "item": call})
        body += event({
            "type": "response.completed",
            "response": {"status": "completed", "output": [call]},
        })
    elif protocol == "chat":
        body = (
            event({
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call-1",
                                    "function": {
                                        "name": "lookup",
                                        "arguments": "{}",
                                    },
                                }
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            })
            + b"data: [DONE]\n\n"
        )
    else:
        body = b"".join((
            event({
                "type": "message_start",
                "message": {"id": "m", "usage": {"input_tokens": 1}},
            }),
            event({
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "call-1",
                    "name": "lookup",
                    "input": {},
                },
            }),
            event({
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 1},
            }),
            event({"type": "message_stop"}),
        ))
    with serving(body) as (endpoint, _received):
        with protocol_client(protocol, endpoint) as client:
            result = completed(stream(client, protocol, schema_format()))
    assert result["output"] == [call]
