import io
import json
from http.server import BaseHTTPRequestHandler

import pytest

from clive.input_history import InputHistory
from clive.providers.general import _chat_messages
from clive.providers.general import _merge_tool_calls
from clive.providers.general import ChatCompletionsClient
from clive.providers.http import Cancellation
from clive.providers.http import iter_server_sent_events
from clive.providers.http import RequestCancelled
from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.loop import _run_session_loop
from clive.session.loop import AiSession
from clive.session.loop import SessionAis
from clive.session.loop import SessionTimeouts
from clive.session.ownership import ResourceOwner
from clive.session.rendering import PlainSessionOutput
from clive.worker_thread import Shutdown
from tests.providers.http_support import http_transport
from tests.providers.http_support import running_server
from tests.providers.http_support import serving_events
from tests.providers.transcript_support import chunks_before_failure
from tests.providers.transcript_support import drain
from tests.providers.transcript_support import SHELL_TEXT


def event(value):
    return f"data: {json.dumps(value)}\n\n".encode()


def collect(stream):
    while True:
        try:
            next(stream)
        except StopIteration as completed:
            return completed.value


@pytest.mark.parametrize("ending", [b"\n\n", b"\r\n\r\n", b"", b"\n"])
def test_sse_done_is_explicit_only_when_requested(ending):
    body = b'data: {"value":1}\n\ndata: [DONE]' + ending
    assert list(iter_server_sent_events(io.BytesIO(body))) == [{"value": 1}]
    assert list(
        iter_server_sent_events(io.BytesIO(body), include_done=True)
    ) == [{"value": 1}, None]
    assert list(
        iter_server_sent_events(
            io.BytesIO(b'data: {"value":1}'), include_done=True
        )
    ) == [{"value": 1}]


def test_truncated_chat_turn_recovers_without_committing_response(tmp_path):
    body = event({"choices": [{"delta": {"content": "partial"}}]})
    body += event({
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call",
                            "function": {"name": "fs", "arguments": "{}"},
                        }
                    ]
                }
            }
        ]
    })

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    history = ConversationHistory(HistoryStore(tmp_path / "conversation.jsonl"))
    with (
        running_server(Handler, timeout=2) as url,
        ChatCompletionsClient(
            url,
            {},
            retry_delays_seconds=(0,),
            timeout_seconds=2,
            transport_options=http_transport(),
        ) as client,
        Shutdown() as shutdown,
    ):

        def stream_response(items, *, cancel, instructions=None):
            return client.stream_text(
                model="test",
                input_items=items,
                instructions=instructions or "",
                reasoning_effort="medium",
                cancel=cancel,
            )

        lines = iter(("first", "second", "/exit"))

        class SessionModel:
            def __init__(self, stream):
                self.auth = None
                self.stream_response = stream
                self.provider = "custom"
                self.model = "test"

        model = SessionModel(stream_response)
        prefix = io.BytesIO()
        owner = ResourceOwner()
        try:
            _run_session_loop(
                io.StringIO(),
                prefix,
                io.StringIO(),
                tmp_path,
                ais=SessionAis([
                    AiSession(
                        "primary", model, history, primary=True, owner=owner
                    )
                ]),
                output=PlainSessionOutput(io.StringIO()),
                custom_commands={},
                input_history=InputHistory(),
                quiet=True,
                color=False,
                pygments_style=None,
                max_shell_output_bytes=1000,
                max_background_jobs=1,
                read_line=lambda _prompt: next(lines),
                timeouts=SessionTimeouts(),
                shutdown=shutdown,
                shell_cancel=Cancellation(),
                cancel=Cancellation(),
            )
            assert [item["role"] for item in history.items()] == [
                "user",
                "user",
            ]
            assert history.items()[1]["content"][0]["text"] == (
                "<user>second</user>"
            )
            assert b"partial" in prefix.getvalue()
        finally:
            owner.close()
            history.close()


@pytest.mark.parametrize("finish", [None, "stop", "length", "tool_calls"])
@pytest.mark.parametrize("done", [False, True])
def test_chat_requires_done_after_text_tools_and_usage(finish, done):
    body = event({"choices": [{"delta": {"content": "partial"}}]})
    body += event({
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call",
                            "function": {"name": "fs", "arguments": "{}"},
                        }
                    ]
                },
                "finish_reason": finish,
            }
        ]
    })
    body += event({
        "choices": [],
        "usage": {"prompt_tokens": 12, "completion_tokens": 3},
    })
    if done:
        body += b"data: [DONE]\n\n"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    with (
        running_server(Handler, timeout=2) as url,
        ChatCompletionsClient(
            url,
            {},
            retry_delays_seconds=(0,),
            timeout_seconds=2,
            transport_options=http_transport(),
        ) as client,
    ):
        stream = client.stream_text(
            cancel=Cancellation(),
            model="test",
            input_items=[],
            instructions="",
            reasoning_effort="medium",
        )
        assert next(stream) == {"type": "text", "text": "partial"}
        if not done:
            with pytest.raises(RuntimeError, match=r"before.*DONE"):
                collect(stream)
        else:
            result = collect(stream)
            assert result["usage"]["input_tokens"] == 12
            assert result["usage"]["output_tokens"] == 3
            assert result["output"][1]["arguments"] == "{}"


def chat_stream(client):
    return client.stream_text(
        cancel=Cancellation(),
        model="test",
        input_items=[],
        instructions="",
        reasoning_effort="medium",
    )


def test_chat_text_is_raw_in_events_and_output():
    body = event({"choices": [{"delta": {"content": SHELL_TEXT}}]})
    body += event({"choices": [], "usage": {}})
    body += b"data: [DONE]\n\n"

    with (
        serving_events(body, timeout=2) as url,
        ChatCompletionsClient(
            url,
            {},
            retry_delays_seconds=(0,),
            timeout_seconds=2,
            transport_options=http_transport(),
        ) as client,
    ):
        chunks, completed = drain(chat_stream(client))

    assert chunks == [
        {"type": "text", "text": SHELL_TEXT},
        {"type": "content_end"},
    ]
    assert completed["output"][0]["content"][0]["text"] == SHELL_TEXT


def test_chat_failure_mid_message_closes_response_before_raising():
    body = event({"choices": [{"delta": {"content": "partial"}}]})

    with (
        serving_events(body, timeout=2) as url,
        ChatCompletionsClient(
            url,
            {},
            retry_delays_seconds=(0,),
            timeout_seconds=2,
            transport_options=http_transport(),
        ) as client,
    ):
        chunks, error = chunks_before_failure(chat_stream(client))

    assert chunks == [
        {"type": "text", "text": "partial"},
        {"type": "content_end"},
    ]
    assert isinstance(error, RuntimeError)
    assert "before [DONE]" in str(error)


def test_chat_stream_closed_mid_message_closes_quietly():
    body = event({"choices": [{"delta": {"content": "partial"}}]})
    body += b"data: [DONE]\n\n"

    with (
        serving_events(body, timeout=2) as url,
        ChatCompletionsClient(
            url,
            {},
            retry_delays_seconds=(0,),
            timeout_seconds=2,
            transport_options=http_transport(),
        ) as client,
    ):
        stream = chat_stream(client)
        assert next(stream) == {"type": "text", "text": "partial"}
        # Abandoning a turn closes the generator; it must not try to yield
        # a content boundary, which Python reports as a RuntimeError.
        stream.close()

        with pytest.raises(StopIteration):
            next(stream)


def test_chat_prior_cancellation_does_not_complete():
    cancel = Cancellation()
    cancel.cancel()
    with ChatCompletionsClient(
        "http://localhost:1",
        {},
        retry_delays_seconds=(0,),
        timeout_seconds=1,
        transport_options=http_transport(),
    ) as client:
        with pytest.raises(RequestCancelled):
            collect(
                client.stream_text(
                    model="test",
                    input_items=[],
                    instructions="",
                    reasoning_effort="medium",
                    cancel=cancel,
                )
            )


@pytest.mark.parametrize("indexed", [False, True])
def test_chat_parallel_calls_preserve_identity_and_metadata(indexed):
    signature = {"google": {"thought_signature": "opaque-signature"}}
    calls = [
        {
            "id": "call-z",
            "type": "function",
            "function": {"name": "echo", "arguments": '{"value":"alpha"}'},
            "extra_content": signature,
        },
        {
            "id": "call-a",
            "type": "function",
            "function": {"name": "echo", "arguments": '{"value":"beta"}'},
        },
    ]
    # Google emits complete indexless calls in separate chunks, followed
    # by stop. Indexed providers use the standard tool_calls finish.
    body = b""
    for index, call in enumerate(calls):
        delta = {**call, "index": index} if indexed else call
        body += event({"choices": [{"delta": {"tool_calls": [delta]}}]})
    body += event({
        "choices": [
            {"delta": {}, "finish_reason": "tool_calls" if indexed else "stop"}
        ]
    })
    body += b"data: [DONE]\n\n"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    with (
        running_server(Handler, timeout=2) as url,
        ChatCompletionsClient(
            url,
            {},
            retry_delays_seconds=(0,),
            timeout_seconds=2,
            transport_options=http_transport(),
        ) as client,
    ):
        result = collect(
            client.stream_text(
                cancel=Cancellation(),
                model="test",
                input_items=[],
                instructions="",
                reasoning_effort="medium",
                response_format={"type": "json_object"},
            )
        )
    assert [call["call_id"] for call in result["output"]] == [
        "call-z",
        "call-a",
    ]
    assert _chat_messages(result["output"], "") == [
        {"role": "assistant", "tool_calls": calls}
    ]


@pytest.mark.parametrize(
    "delta",
    [
        {"function": {"name": "echo", "arguments": "{}"}},
        {"id": "one", "function": {"arguments": "{}"}},
        {"id": "one", "function": {"name": "echo", "arguments": "{"}},
        {"id": "one", "function": {"name": "echo", "arguments": "[]"}},
        {"index": -1},
        {"index": True},
    ],
)
def test_ambiguous_tool_delta_is_rejected_without_accumulating_call(delta):
    calls = {}
    with pytest.raises(ValueError):
        _merge_tool_calls(calls, [delta])
    assert calls == {}


def test_repeated_indexless_id_is_rejected_without_concatenating_calls():
    calls = {}
    delta = {"id": "one", "function": {"name": "echo", "arguments": "{}"}}
    _merge_tool_calls(calls, [delta])
    with pytest.raises(ValueError, match="duplicate indexless"):
        _merge_tool_calls(calls, [delta])
    assert list(calls.values()) == [
        {
            "type": "function_call",
            "call_id": "one",
            "name": "echo",
            "arguments": "{}",
        }
    ]
