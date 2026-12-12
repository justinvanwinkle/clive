import json

import pytest

from clive.auth import NotAuthenticated
from clive.configuration import ConfigView
from clive.constants import ANTHROPIC_BREAKPOINT_CAP
from clive.constants import CLAUDE_OAUTH_SYSTEM_PREFIX
from clive.providers.anthropic import _messages
from clive.providers.anthropic import Anthropic
from clive.providers.anthropic import AnthropicAuth
from clive.providers.anthropic import claude_subscription_client
from clive.providers.anthropic import MessagesClient
from clive.providers.http import Cancellation
from tests.providers.http_support import http_transport
from tests.providers.http_support import QuietHandler
from tests.providers.http_support import running_server
from tests.providers.http_support import serving_events
from tests.providers.transcript_support import chunks_before_failure
from tests.providers.transcript_support import drain
from tests.providers.transcript_support import event
from tests.providers.transcript_support import SHELL_TEXT

RETRY_DELAYS_SECONDS = (0,)


def _count_cache_controls(messages):
    count = 0
    for message in messages:
        count += "cache_control" in message
        content = message.get("content")
        if isinstance(content, list):
            count += sum("cache_control" in block for block in content)
    return count


class FakeOAuthAuth:
    def request_headers(self):
        return {
            "Authorization": "Bearer oauth-token",
            "User-Agent": "claude-cli/test",
        }

    def system_prefix_texts(self):
        return ["billing block", CLAUDE_OAUTH_SYSTEM_PREFIX]


@pytest.fixture
def messages_server():
    received = {}

    class Handler(QuietHandler):
        def do_GET(self):
            if self.path != "/health":
                self.send_error(404)
                return
            status = received.get("health_status", "healthy")
            body = json.dumps({"status": status}).encode()
            self.send_body(body, content_type="application/json")

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            received["headers"] = dict(self.headers)
            received["path"] = self.path
            received["payload"] = json.loads(self.rfile.read(length))
            requests = received.setdefault("requests", [])
            requests.append({
                "headers": {
                    name.lower(): value for name, value in self.headers.items()
                }
            })
            if self.path == "/session-conflict" and len(requests) == 1:
                body = json.dumps({
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": (
                            "This session advanced while the request was "
                            "waiting. Retry with the latest conversation "
                            "history or use a distinct session ID."
                        ),
                    },
                }).encode()
                self.send_body(
                    body, status=400, content_type="application/json"
                )
                return
            if self.path == "/error":
                body = (
                    b"event: error\n"
                    b'data: {"type":"error","error":'
                    b'{"type":"overloaded_error","message":"busy"}}\n\n'
                )
                self.send_body(body, content_type="text/event-stream")
                return
            if self.path.split("?")[0] == "/tools":
                body = (
                    b"event: message_start\n"
                    b'data: {"type":"message_start","message":'
                    b'{"id":"msg_tools","usage":{"input_tokens":10}}}\n\n'
                    b"event: content_block_start\n"
                    b'data: {"type":"content_block_start","index":0,'
                    b'"content_block":{"type":"text","text":""}}\n\n'
                    b"event: content_block_delta\n"
                    b'data: {"type":"content_block_delta","index":0,'
                    b'"delta":{"type":"text_delta","text":"checking"}}'
                    b"\n\n"
                    b"event: content_block_stop\n"
                    b'data: {"type":"content_block_stop","index":0}\n\n'
                    b"event: content_block_start\n"
                    b'data: {"type":"content_block_start","index":1,'
                    b'"content_block":{"type":"tool_use","id":"toolu_1",'
                    b'"name":"fs","input":{}}}\n\n'
                    b"event: content_block_delta\n"
                    b'data: {"type":"content_block_delta","index":1,'
                    b'"delta":{"type":"input_json_delta",'
                    b'"partial_json":"{\\"ops\\":"}}\n\n'
                    b"event: content_block_delta\n"
                    b'data: {"type":"content_block_delta","index":1,'
                    b'"delta":{"type":"input_json_delta",'
                    b'"partial_json":"[]}"}}\n\n'
                    b"event: content_block_stop\n"
                    b'data: {"type":"content_block_stop","index":1}\n\n'
                    b"event: message_delta\n"
                    b'data: {"type":"message_delta","delta":'
                    b'{"stop_reason":"tool_use"},'
                    b'"usage":{"output_tokens":5}}\n\n'
                    b"event: message_stop\n"
                    b'data: {"type":"message_stop"}\n\n'
                )
                self.send_body(body, content_type="text/event-stream")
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
            self.send_body(body, content_type="text/event-stream")

    with running_server(Handler, timeout=2) as url:
        yield f"{url}/messages", received


def api_client(
    endpoint,
    *,
    model="test-model",
    max_tokens=4096,
    instructions="system prompt",
    api_key="api-key",
    **options,
):
    return Anthropic(
        AnthropicAuth(api_key),
        {"endpoint": endpoint, "model": model, "max_tokens": max_tokens},
        instructions,
        api_version="api-key-version",
        retry_delays_seconds=RETRY_DELAYS_SECONDS,
        timeout_seconds=5,
        transport_options=http_transport(),
        **options,
    )


def test_stream_response_translates_messages_and_yields_deltas(messages_server):
    endpoint, received = messages_server
    client = api_client(endpoint)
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
    client.set_model("changed-model")

    stream = client.stream_response(conversation, cancel=Cancellation())
    deltas = []
    while True:
        try:
            deltas.append(next(stream))
        except StopIteration as completed:
            response = completed.value
            break

    assert deltas == [
        {"type": "text", "text": "hello"},
        {"type": "text", "text": " world"},
        {"type": "content_end"},
    ]
    assert response == {
        "outcome": "completed",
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
        "model": "changed-model",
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
                "content": [
                    {
                        "type": "text",
                        "text": "command output",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            },
        ],
        "max_tokens": 4096,
        "stream": True,
    }
    received_headers = received["headers"]
    assert isinstance(received_headers, dict)
    headers = {name.lower(): value for name, value in received_headers.items()}
    assert headers["x-api-key"] == "api-key"
    assert headers["anthropic-version"] == "api-key-version"
    assert headers["content-type"] == "application/json"
    assert "content-encoding" not in headers


def test_anthropic_rejects_reasoning_effort_change():
    client = api_client("https://example.invalid", model="m", max_tokens=1)

    with pytest.raises(ValueError, match="unavailable"):
        client.set_reasoning_effort("high")


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_adaptive_thinking_sends_native_effort(messages_server, effort):
    endpoint, received = messages_server
    client = api_client(endpoint, model="claude-sonnet-5-5", instructions="")
    client.set_reasoning_effort(effort)

    list(client.stream_response([], cancel=Cancellation()))

    assert received["payload"]["thinking"] == {"type": "adaptive"}
    assert received["payload"]["output_config"]["effort"] == effort


@pytest.mark.parametrize(
    ("model", "thinking_type", "native_effort"),
    [
        ("claude-sonnet-5-5", "between_tools", "low"),
        ("claude-sonnet-5", "disabled", None),
        ("claude-opus-5-5", "adaptive", "low"),
    ],
)
def test_none_uses_lowest_supported_thinking_mode(
    messages_server, model, thinking_type, native_effort
):
    endpoint, received = messages_server
    client = api_client(endpoint, model=model, instructions="")
    client.set_reasoning_effort("none")
    list(client.stream_response([], cancel=Cancellation()))

    assert received["payload"]["thinking"] == {"type": thinking_type}
    if native_effort is None:
        assert "output_config" not in received["payload"]
    else:
        assert received["payload"]["output_config"]["effort"] == native_effort


@pytest.mark.parametrize("model", ["claude-opus-4-6", "claude-sonnet-4-6"])
def test_claude46_max_sends_native_max(messages_server, model):
    endpoint, received = messages_server
    client = api_client(endpoint, model=model, instructions="")
    client.set_reasoning_effort("max")
    list(client.stream_response([], cancel=Cancellation()))

    assert received["payload"]["thinking"] == {"type": "adaptive"}
    assert received["payload"]["output_config"]["effort"] == "max"


def test_thinking_effort_and_response_schema_coexist(messages_server):
    endpoint, received = messages_server
    client = api_client(endpoint, model="claude-sonnet-5-5", instructions="")
    schema = {"type": "object", "properties": {}}
    client.set_reasoning_effort("high")
    list(
        client.stream_response(
            [],
            cancel=Cancellation(),
            response_format={
                "type": "json_schema",
                "name": "answer",
                "schema": schema,
                "strict": True,
            },
        )
    )

    assert received["payload"]["output_config"] == {
        "effort": "high",
        "format": {"type": "json_schema", "schema": schema},
    }


def test_legacy_thinking_budget_respects_output_cap(messages_server):
    endpoint, received = messages_server
    client = api_client(
        endpoint,
        model="claude-sonnet-4-5",
        instructions="",
        thinking_budgets={"high": 8192},
    )
    client.set_reasoning_effort("high")
    list(client.stream_response([], cancel=Cancellation()))

    assert received["payload"]["thinking"] == {
        "type": "enabled",
        "budget_tokens": 4095,
    }
    with pytest.raises(ValueError, match="at least 1025"):
        list(client.stream_response([], cancel=Cancellation(), max_tokens=1024))


def test_stream_response_without_api_key_fails_before_request():
    client = api_client("https://api.anthropic.com/v1/messages", api_key=None)

    with pytest.raises(NotAuthenticated, match="ANTHROPIC_API_KEY"):
        client.stream_response([], cancel=Cancellation())


def test_stream_error_fails_visibly(messages_server):
    endpoint, _ = messages_server
    client = api_client(endpoint.replace("/messages", "/error"))

    with pytest.raises(RuntimeError, match="overloaded_error: busy"):
        next(client.stream_response([], cancel=Cancellation()))


def subscription_client(endpoint):
    auth = FakeOAuthAuth()
    settings = ConfigView({
        "endpoint": endpoint,
        "api_version": "subscription-version",
        "beta": ["test-beta", "{oauth_beta}"],
        "oauth_beta": "test-oauth",
    })
    return Anthropic(
        auth,
        {"endpoint": endpoint, "model": "m", "max_tokens": 100},
        "system prompt",
        api_version=settings.api_version,
        retry_delays_seconds=RETRY_DELAYS_SECONDS,
        timeout_seconds=5,
        client=claude_subscription_client(
            settings,
            auth,
            retry_delays_seconds=RETRY_DELAYS_SECONDS,
            timeout_seconds=5,
            transport_options=http_transport(),
        ),
        transport_options=http_transport(),
    )


def test_subscription_sends_oauth_identity_and_claude_code_prefix(
    messages_server,
):
    endpoint, received = messages_server
    client = subscription_client(endpoint)

    assert drain(client.stream_response([], cancel=Cancellation()))

    headers = {
        name.lower(): value for name, value in received["headers"].items()
    }
    assert headers["authorization"] == "Bearer oauth-token"
    assert headers["anthropic-version"] == "subscription-version"
    assert headers["anthropic-beta"] == "test-beta,test-oauth"
    assert headers["user-agent"] == "claude-cli/test"
    assert headers["x-app"] == "cli"
    assert headers["accept-encoding"] == "zstd"
    assert "x-api-key" not in headers
    assert received["path"] == "/messages?beta=true"
    # The identity blocks must stay separate; the endpoint rejects the
    # identity sentence when merged into the caller's prompt text.
    assert received["payload"]["system"] == [
        {"type": "text", "text": "billing block"},
        {"type": "text", "text": CLAUDE_OAUTH_SYSTEM_PREFIX},
        {
            "type": "text",
            "text": "system prompt",
            "cache_control": {"type": "ephemeral"},
        },
    ]


def test_subscription_keeps_client_tool_names_unchanged(messages_server):
    endpoint, received = messages_server
    client = subscription_client(endpoint.replace("/messages", "/tools"))
    conversation = [
        {
            "type": "function_call",
            "call_id": "toolu_old",
            "name": "fs",
            "arguments": '{"ops":[]}',
        },
        {
            "type": "function_call_output",
            "call_id": "toolu_old",
            "output": "done",
        },
    ]
    tools = [
        {
            "name": "fs",
            "description": "file operations",
            "parameters": {"type": "object", "properties": {}},
            "strict": False,
        }
    ]

    stream = client.stream_response(
        conversation, cancel=Cancellation(), tools=tools
    )
    assert next(stream) == {"type": "text", "text": "checking"}
    assert next(stream) == {"type": "content_end"}
    with pytest.raises(StopIteration) as done:
        next(stream)

    # A renamed tool is billed as a third-party app and rejected on plans
    # without extra usage, so names travel exactly as the session defines.
    assert received["path"] == "/tools?beta=true"
    assert received["payload"]["tools"][0]["name"] == "fs"
    replayed = received["payload"]["messages"][0]["content"][0]
    assert replayed == {
        "type": "tool_use",
        "id": "toolu_old",
        "name": "fs",
        "input": {"ops": []},
    }
    assert done.value.value["output"][1] == {
        "type": "function_call",
        "call_id": "toolu_1",
        "name": "fs",
        "arguments": '{"ops":[]}',
    }


def test_anthropic_declares_tool_support():
    client = api_client("https://example.invalid", model="m", max_tokens=1)

    assert client.supports_tools is True


def test_stream_response_translates_and_returns_tools(messages_server):
    endpoint, received = messages_server
    client = api_client(
        endpoint.replace("/messages", "/tools"), model="m", max_tokens=100
    )
    conversation = [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "calling"}],
        },
        {
            "type": "function_call",
            "call_id": "toolu_old",
            "name": "fs",
            "arguments": '{"ops":[]}',
        },
        {
            "type": "function_call_output",
            "call_id": "toolu_old",
            "output": "done",
        },
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "continue"}],
        },
    ]
    tools = [
        {
            "name": "fs",
            "description": "file operations",
            "parameters": {
                "type": "object",
                "properties": {"ops": {"type": "array"}},
            },
            "strict": False,
        }
    ]

    stream = client.stream_response(
        conversation, cancel=Cancellation(), tools=tools
    )
    assert next(stream) == {"type": "text", "text": "checking"}
    assert next(stream) == {"type": "content_end"}
    with pytest.raises(StopIteration) as done:
        next(stream)

    assert done.value.value["output"] == [
        {
            "id": "msg_tools",
            "type": "message",
            "role": "assistant",
            "phase": "final",
            "content": [{"type": "output_text", "text": "checking"}],
        },
        {
            "type": "function_call",
            "call_id": "toolu_1",
            "name": "fs",
            "arguments": '{"ops":[]}',
        },
    ]
    assert done.value.value["usage"]["output_tokens"] == 5
    assert received["payload"]["messages"] == [
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "calling"},
                {
                    "type": "tool_use",
                    "id": "toolu_old",
                    "name": "fs",
                    "input": {"ops": []},
                },
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_old",
                    "content": "done",
                },
                {
                    "type": "text",
                    "text": "continue",
                    "cache_control": {"type": "ephemeral"},
                },
            ],
        },
    ]
    assert received["payload"]["tools"] == [
        {
            "name": "fs",
            "description": "file operations",
            "input_schema": {
                "type": "object",
                "properties": {"ops": {"type": "array"}},
            },
            "cache_control": {"type": "ephemeral"},
        }
    ]


def test_messages_keeps_tool_results_ahead_of_reminders_between_them():
    # Journal order from a real session: a retention reminder was recorded
    # between two results of the same parallel call batch. Anthropic stops
    # matching tool_use ids at the first text block of the next message.
    conversation = [
        {
            "type": "function_call",
            "call_id": "a",
            "name": "fs",
            "arguments": "{}",
        },
        {
            "type": "function_call",
            "call_id": "b",
            "name": "fs",
            "arguments": "{}",
        },
        {"type": "function_call_output", "call_id": "a", "output": "A"},
        {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": "reminder"}],
        },
        {"type": "function_call_output", "call_id": "b", "output": "B"},
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "go"}],
        },
    ]

    messages, anchor = _messages(conversation, ephemeral_tail=1)

    assert messages[1]["content"] == [
        {"type": "tool_result", "tool_use_id": "a", "content": "A"},
        {"type": "tool_result", "tool_use_id": "b", "content": "B"},
        {"type": "text", "text": "reminder"},
        {"type": "text", "text": "go"},
    ]
    # The anchor recorded before the ephemeral tail still names the reminder
    # block, whose index rose when the "b" result was inserted ahead of it.
    assert anchor == (1, 2)


@pytest.mark.parametrize("arguments", ['{"ops": [{"key": "fix"', "[1, 2]", ""])
def test_messages_replays_malformed_tool_arguments(arguments):
    conversation = [
        {
            "type": "function_call",
            "call_id": "toolu_1",
            "name": "fs",
            "arguments": arguments,
        }
    ]

    assert _messages(conversation)[0] == [
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "toolu_1", "name": "fs", "input": {}}
            ],
        }
    ]


def test_prompt_caching_marks_last_tool_and_latest_user_message(
    messages_server,
):
    endpoint, received = messages_server
    client = api_client(endpoint)
    tools = [
        {"name": "tool1", "parameters": {"type": "object"}},
        {"name": "tool2", "parameters": {"type": "object"}},
        {"name": "tool3", "parameters": {"type": "object"}},
    ]
    conversation = [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "first question"}],
        },
        {
            "role": "assistant",
            "content": [
                {
                    "type": "output_text",
                    "text": "first answer",
                    "annotations": [],
                }
            ],
        },
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "second question"}],
        },
    ]
    stream = client.stream_response(
        conversation, cancel=Cancellation(), tools=tools
    )
    list(stream)

    payload = received["payload"]
    assert "cache_control" not in payload["tools"][0]
    assert "cache_control" not in payload["tools"][1]
    assert payload["tools"][2]["cache_control"] == {"type": "ephemeral"}

    assert payload["system"][0]["cache_control"] == {"type": "ephemeral"}

    assert "cache_control" not in payload["messages"][0]["content"][0]
    assert "cache_control" not in payload["messages"][1]["content"][0]
    assert payload["messages"][2]["content"][0]["cache_control"] == {
        "type": "ephemeral"
    }

    tool_bps = sum(1 for t in payload["tools"] if "cache_control" in t)
    system_bps = sum(1 for s in payload["system"] if "cache_control" in s)
    message_bps = _count_cache_controls(payload["messages"])
    assert tool_bps == 1
    assert system_bps == 1
    assert message_bps == 1
    assert tool_bps + system_bps + message_bps <= ANTHROPIC_BREAKPOINT_CAP


def test_prompt_caching_marks_tool_result_content_block(messages_server):
    endpoint, received = messages_server
    client = api_client(endpoint)
    conversation = [
        {"role": "user", "content": [{"type": "input_text", "text": "run"}]},
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "bash",
            "arguments": '{"cmd":"ls"}',
        },
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": "file.txt",
        },
    ]
    stream = client.stream_response(conversation, cancel=Cancellation())
    list(stream)

    payload = received["payload"]
    tool_result_msg = payload["messages"][-1]
    assert tool_result_msg["role"] == "user"
    assert tool_result_msg["content"][-1] == {
        "type": "tool_result",
        "tool_use_id": "call_1",
        "content": "file.txt",
        "cache_control": {"type": "ephemeral"},
    }


def test_prompt_caching_marks_only_last_block_in_multiblock_user_message(
    messages_server,
):
    endpoint, received = messages_server
    client = api_client(endpoint)
    conversation = [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "part 1"},
                {"type": "input_text", "text": "part 2"},
            ],
        }
    ]
    stream = client.stream_response(conversation, cancel=Cancellation())
    list(stream)

    payload = received["payload"]
    content = payload["messages"][0]["content"]
    assert len(content) == 2
    assert "cache_control" not in content[0]
    assert content[1]["cache_control"] == {"type": "ephemeral"}


def test_prompt_caching_enforces_breakpoint_cap(messages_server):
    endpoint, received = messages_server
    client = MessagesClient(
        endpoint,
        {"x-api-key": "api-key"},
        retry_delays_seconds=RETRY_DELAYS_SECONDS,
        timeout_seconds=5,
        transport_options=http_transport(),
    )
    tools = [
        {"name": "t1", "parameters": {"type": "object"}},
        {"name": "t2", "parameters": {"type": "object"}},
    ]
    # Messages already contain 4 cache_control breakpoints
    messages = [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": f"msg {i}",
                    "cache_control": {"type": "ephemeral"},
                }
            ],
        }
        for i in range(4)
    ]
    messages.append({
        "role": "user",
        "content": [{"type": "text", "text": "latest"}],
    })

    stream = client.stream_text(
        cancel=Cancellation(),
        model="test-model",
        messages=messages,
        system_prompt="sys",
        max_tokens=100,
        tools=tools,
    )
    list(stream)

    payload = received["payload"]
    tool_bps = sum(1 for t in payload["tools"] if "cache_control" in t)
    system_bps = sum(1 for s in payload["system"] if "cache_control" in s)
    message_bps = _count_cache_controls(payload["messages"])

    assert tool_bps == 1
    assert system_bps == 1
    # 2 breakpoints were used by tools and system, leaving 2 for messages
    assert message_bps == 2
    assert tool_bps + system_bps + message_bps == ANTHROPIC_BREAKPOINT_CAP


def test_prompt_caching_handles_trailing_assistant_message(messages_server):
    endpoint, received = messages_server
    client = MessagesClient(
        endpoint,
        {"x-api-key": "api-key"},
        retry_delays_seconds=RETRY_DELAYS_SECONDS,
        timeout_seconds=5,
        transport_options=http_transport(),
    )
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "prompt"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "prefill"}]},
    ]
    stream = client.stream_text(
        cancel=Cancellation(),
        model="test-model",
        messages=messages,
        system_prompt="sys",
        max_tokens=100,
    )
    list(stream)

    payload = received["payload"]
    # The user message before the assistant prefill is cached
    assert payload["messages"][0]["content"][0]["cache_control"] == {
        "type": "ephemeral"
    }
    assert "cache_control" not in payload["messages"][1]["content"][0]


def test_prompt_caching_does_not_mutate_caller_input(messages_server):
    endpoint, _ = messages_server
    client = api_client(endpoint)
    tools = [{"name": "tool1", "parameters": {"type": "object"}}]
    conversation = [
        {"role": "user", "content": [{"type": "input_text", "text": "hello"}]}
    ]
    stream = client.stream_response(
        conversation, cancel=Cancellation(), tools=tools
    )
    list(stream)

    assert "cache_control" not in tools[0]
    assert "cache_control" not in conversation[0]["content"][0]


def test_prompt_caching_anchors_before_ephemeral_tail(messages_server):
    endpoint, received = messages_server
    client = api_client(endpoint)
    tools = [{"name": "tool1", "parameters": {"type": "object"}}]
    conversation = [
        {"role": "user", "content": [{"type": "input_text", "text": "q1"}]},
        {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "a1"}],
        },
        {"role": "user", "content": [{"type": "input_text", "text": "q2"}]},
        {
            "role": "developer",
            "content": [{"type": "input_text", "text": "reminder"}],
        },
    ]
    stream = client.stream_response(
        conversation, cancel=Cancellation(), tools=tools, ephemeral_tail=1
    )
    list(stream)

    payload = received["payload"]
    # The developer reminder merges into the preceding user message, so the
    # breakpoint has to select a block rather than the last message.
    blocks = payload["messages"][2]["content"]
    assert blocks[1]["text"] == "reminder"
    assert "cache_control" not in blocks[1]
    assert blocks[0]["cache_control"] == {"type": "ephemeral"}


def test_prompt_caching_with_cache_ttl_1h_sets_1h_ttl_on_all_breakpoints(
    messages_server,
):
    endpoint, received = messages_server
    client = MessagesClient(
        endpoint,
        {"x-api-key": "api-key"},
        retry_delays_seconds=RETRY_DELAYS_SECONDS,
        timeout_seconds=5,
        transport_options=http_transport(),
    )
    tools = [
        {"name": "tool1", "parameters": {"type": "object"}},
        {"name": "tool2", "parameters": {"type": "object"}},
    ]
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "turn 1"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "reply 1"}]},
        {"role": "user", "content": [{"type": "text", "text": "turn 2"}]},
    ]
    stream = client.stream_text(
        cancel=Cancellation(),
        model="test-model",
        messages=messages,
        system_prompt="sys prompt",
        max_tokens=1,
        tools=tools,
        cache_ttl="1h",
    )
    list(stream)

    payload = received["payload"]
    expected_cache = {"type": "ephemeral", "ttl": "1h"}

    assert payload["max_tokens"] == 1
    assert "cache_control" not in payload["tools"][0]
    assert payload["tools"][1]["cache_control"] == expected_cache
    assert payload["system"][0]["cache_control"] == expected_cache
    assert (
        payload["messages"][2]["content"][0]["cache_control"] == expected_cache
    )


def test_stream_response_forwards_max_tokens_and_cache_ttl(messages_server):
    endpoint, received = messages_server
    client = api_client(endpoint)
    tools = [{"name": "tool1", "parameters": {"type": "object"}}]
    conversation = [
        {"role": "user", "content": [{"type": "input_text", "text": "hello"}]}
    ]
    stream = client.stream_response(
        conversation,
        cancel=Cancellation(),
        tools=tools,
        max_tokens=1,
        cache_ttl="1h",
    )
    list(stream)

    payload = received["payload"]
    expected_cache = {"type": "ephemeral", "ttl": "1h"}
    assert payload["max_tokens"] == 1
    assert payload["tools"][0]["cache_control"] == expected_cache
    assert payload["system"][0]["cache_control"] == expected_cache
    assert (
        payload["messages"][0]["content"][0]["cache_control"] == expected_cache
    )


def test_stream_response_merges_instructions_into_system_prompt(
    messages_server,
):
    endpoint, received = messages_server
    client = api_client(endpoint)
    conversation = [
        {"role": "user", "content": [{"type": "input_text", "text": "hello"}]}
    ]
    stream = client.stream_response(
        conversation, cancel=Cancellation(), instructions="extra instructions"
    )
    list(stream)

    payload = received["payload"]
    assert payload["system"][0]["text"] == (
        "system prompt\n\nextra instructions"
    )


def messages_client(url):
    return Anthropic(
        AnthropicAuth("api-key"),
        {"endpoint": url, "model": "test-model", "max_tokens": 100},
        "system prompt",
        api_version="test",
        retry_delays_seconds=RETRY_DELAYS_SECONDS,
        timeout_seconds=5,
        transport_options=http_transport(),
    )


MESSAGE_START = event({
    "type": "message_start",
    "message": {"id": "msg_markup", "usage": {"input_tokens": 1}},
})
TEXT_BLOCK_START = event({
    "type": "content_block_start",
    "index": 0,
    "content_block": {"type": "text", "text": ""},
})


def text_delta(text):
    return event({
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": text},
    })


def test_messages_text_is_raw_in_stream_and_output():
    body = (
        MESSAGE_START
        + TEXT_BLOCK_START
        + text_delta(SHELL_TEXT)
        + event({"type": "content_block_stop", "index": 0})
        + event({
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 1},
        })
        + event({"type": "message_stop"})
    )

    with serving_events(body, timeout=2) as url:
        chunks, completed = drain(
            messages_client(url).stream_response([], cancel=Cancellation())
        )

    assert chunks == [
        {"type": "text", "text": SHELL_TEXT},
        {"type": "content_end"},
    ]
    assert completed["output"][0]["content"] == [
        {"type": "output_text", "text": SHELL_TEXT}
    ]


@pytest.mark.parametrize(
    ("start_usage", "delta_usage", "totals"),
    [
        ({}, {}, None),
        ({"usage": None}, {"usage": {"output_tokens": 3}}, None),
        ({"usage": {"input_tokens": 4}}, {}, None),
        (
            {"usage": {"input_tokens": 0}},
            {"usage": {"output_tokens": 0}},
            (0, 0),
        ),
    ],
)
def test_messages_usage_absence_preserves_completed_tool_call(
    start_usage, delta_usage, totals
):
    body = (
        event({
            "type": "message_start",
            "message": {"id": "msg_usage", **start_usage},
        })
        + event({
            "type": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "tool_use",
                "id": "tool_usage",
                "name": "inspect",
                "input": {"count": 1},
            },
        })
        + event({"type": "content_block_stop", "index": 0})
        + event({
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            **delta_usage,
        })
        + event({"type": "message_stop"})
    )
    with serving_events(body, timeout=2) as url:
        _, completed = drain(
            messages_client(url).stream_response([], cancel=Cancellation())
        )

    assert completed["outcome"] == "tool_calls"
    assert completed["output"] == [
        {
            "type": "function_call",
            "call_id": "tool_usage",
            "name": "inspect",
            "arguments": '{"count":1}',
        }
    ]
    if totals is None:
        assert completed["usage"] is None
    else:
        assert (
            completed["usage"]["input_tokens"],
            completed["usage"]["output_tokens"],
        ) == totals


def test_messages_error_mid_message_closes_response_before_raising():
    body = (
        MESSAGE_START
        + TEXT_BLOCK_START
        + text_delta("partial")
        + event({
            "type": "error",
            "error": {"type": "overloaded_error", "message": "busy"},
        })
    )

    with serving_events(body, timeout=2) as url:
        chunks, error = chunks_before_failure(
            messages_client(url).stream_response([], cancel=Cancellation())
        )

    assert chunks == [
        {"type": "text", "text": "partial"},
        {"type": "content_end"},
    ]
    assert isinstance(error, RuntimeError)
    assert "overloaded_error" in str(error)


def test_thinking_deltas_and_signed_blocks_preserve_replay_order():
    thinking = {"type": "thinking", "thinking": "consider", "signature": "sig"}
    redacted = {"type": "redacted_thinking", "data": "opaque"}
    body = (
        MESSAGE_START
        + event({
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": ""},
        })
        + event({
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "consider"},
        })
        + event({
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "sig"},
        })
        + event({"type": "content_block_stop", "index": 0})
        + event({
            "type": "content_block_start",
            "index": 1,
            "content_block": redacted,
        })
        + event({"type": "content_block_stop", "index": 1})
        + event({
            "type": "content_block_start",
            "index": 2,
            "content_block": {"type": "text", "text": "answer"},
        })
        + event({"type": "content_block_stop", "index": 2})
        + event({
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 5},
        })
        + event({"type": "message_stop"})
    )
    with serving_events(body, timeout=2) as url:
        chunks, completed = drain(
            messages_client(url).stream_response([], cancel=Cancellation())
        )

    assert chunks == [
        {"type": "reasoning", "text": "consider"},
        {"type": "content_end"},
        {"type": "text", "text": "answer"},
        {"type": "content_end"},
    ]
    replayed, _anchor = _messages(completed["output"])
    assert replayed == [
        {
            "role": "assistant",
            "content": [thinking, redacted, {"type": "text", "text": "answer"}],
        }
    ]
    assert completed["outcome"] == "completed"
