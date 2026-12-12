import json
import queue
import threading
import time
from compression import zstd
from contextlib import contextmanager

import pytest

from clive.configuration import load_config
from clive.providers.codex import Codex
from clive.providers.http import Cancellation
from clive.providers.http import RequestCancelled
from clive.providers.openai import OpenAIResponseError
from clive.providers.openai import ResponsesClient
from tests.providers.http_support import http_transport
from tests.providers.http_support import QuietHandler
from tests.providers.http_support import running_server
from tests.providers.transcript_support import chunks_before_failure
from tests.providers.transcript_support import drain
from tests.providers.transcript_support import event
from tests.providers.transcript_support import SHELL_TEXT

RETRY_DELAYS_SECONDS = (0,)


class Credentials:
    access_token = "token"
    account_id = "account"


class FakeAuth:
    def valid_credentials(self):
        return Credentials()


class ResponsesHandler(QuietHandler):
    def send_events(self, body):
        self.send_body(
            zstd.compress(body, level=4),
            content_type="text/event-stream",
            headers=(("Content-Encoding", "zstd"),),
        )


@pytest.fixture
def responses_server():
    received = queue.Queue()

    class Handler(ResponsesHandler):
        def do_POST(self):
            received.put({
                "headers": dict(self.headers),
                "payload": json.loads(zstd.decompress(self.read_body())),
            })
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
                b'"text":"hello world"}]}}\n\n'
                + f"data: {json.dumps(completed)}\n\n".encode()
            )
            self.send_events(body)

    with running_server(Handler, timeout=2) as url:
        yield f"{url}/responses", received


@contextmanager
def serving(body):
    """Serve one fixed server-sent event stream over loopback."""

    class Handler(ResponsesHandler):
        def do_POST(self):
            self.read_body()
            self.send_events(body)

    with running_server(Handler, timeout=2) as url:
        yield f"{url}/responses"


@contextmanager
def serving_sequence(*bodies):
    remaining = queue.Queue()
    for body in bodies:
        remaining.put(body)
    requests = queue.Queue()

    class Handler(ResponsesHandler):
        def do_POST(self):
            self.read_body()
            requests.put(self.path)
            self.send_events(remaining.get_nowait())

    with running_server(Handler, timeout=2) as url:
        yield f"{url}/responses", requests


def response_client(endpoint, *, delays=RETRY_DELAYS_SECONDS):
    return ResponsesClient(
        endpoint,
        {},
        retry_delays_seconds=delays,
        timeout_seconds=5,
        transport_options=http_transport(),
    )


def empty_response_stream(client, *, instructions="", effort="medium"):
    return client.stream_text(
        cancel=Cancellation(),
        model="test-model",
        input_items=[],
        instructions=instructions,
        reasoning_effort=effort,
    )


def stream_of(body):
    with serving(body) as endpoint:
        return list(
            empty_response_stream(
                response_client(endpoint), instructions="system prompt"
            )
        )


def completed_response_of(body):
    with serving(body) as endpoint:
        stream = empty_response_stream(
            response_client(endpoint), instructions="system prompt"
        )
        _, response = drain(stream)
        return response


COMPLETED_EVENT = (
    b'data: {"type":"response.completed","response":{"id":"r",'
    b'"output":[],"usage":null}}\n\n'
)


@pytest.mark.parametrize(
    "error_event",
    [
        (
            b'data: {"type":"response.failed","response":{"error":'
            b'{"code":"server_error","message":"retry"}}}\n\n'
        ),
        (
            b'data: {"type":"error","error":{"code":"server_is_overloaded",'
            b'"type":"service_unavailable_error","message":"overloaded"}}\n\n'
        ),
        (
            b'data: {"type":"response.failed","response":{"error":'
            b'{"code":"rate_limit_exceeded","message":"rate limit"}}}\n\n'
        ),
    ],
)
def test_server_error_retries_after_reasoning_without_response_text(
    error_event,
):
    failed = (
        b'data: {"type":"response.reasoning_summary_text.delta",'
        b'"delta":"Planning"}\n\n' + error_event
    )
    completed = (
        b'data: {"type":"response.output_text.delta","delta":"done"}\n\n'
        + COMPLETED_EVENT
    )
    with serving_sequence(failed, completed) as (endpoint, requests):
        events = list(empty_response_stream(response_client(endpoint)))

    assert events == [
        {"type": "reasoning", "text": "Planning"},
        {"type": "content_end"},
        {"type": "text", "text": "done"},
        {"type": "content_end"},
    ]
    assert requests.qsize() == 2


@pytest.mark.parametrize("delays", [(), (0,)])
def test_server_errors_exhaust_http_event_retry_schedule(delays):
    failed = (
        b'data: {"type":"error","error":{"code":"server_error",'
        b'"message":"unavailable"}}\n\n'
    )
    attempts = 1 + len(delays)
    responses = [failed] * attempts + [COMPLETED_EVENT]
    with serving_sequence(*responses) as (endpoint, requests):
        stream = empty_response_stream(response_client(endpoint, delays=delays))
        with pytest.raises(OpenAIResponseError, match="unavailable"):
            list(stream)

    assert requests.qsize() == attempts


def test_server_error_after_response_text_is_not_retried():
    failed = (
        b'data: {"type":"response.output_text.delta","delta":"partial"}\n\n'
        b'data: {"type":"response.failed","response":{"error":'
        b'{"code":"server_error","message":"retry"}}}\n\n'
    )
    with serving_sequence(failed, COMPLETED_EVENT) as (endpoint, requests):
        stream = empty_response_stream(response_client(endpoint))

        chunks, error = chunks_before_failure(stream)

    assert chunks == [
        {"type": "text", "text": "partial"},
        {"type": "content_end"},
    ]
    assert isinstance(error, OpenAIResponseError)
    assert requests.qsize() == 1


@pytest.mark.parametrize(
    ("summary_events", "expected"),
    [
        pytest.param(
            b'data: {"type":"response.reasoning_summary_part.added",'
            b'"part":{}}\n\n'
            b'data: {"type":"response.reasoning_summary_text.delta",'
            b'"delta":"weighing "}\n\n'
            b'data: {"type":"response.reasoning_summary_text.delta",'
            b'"delta":"a & b"}\n\n'
            b'data: {"type":"response.reasoning_summary_text.done",'
            b'"text":"weighing a & b"}\n\n',
            [
                {"type": "reasoning", "text": "weighing "},
                {"type": "reasoning", "text": "a & b"},
                {"type": "content_end"},
                {"type": "text", "text": "done"},
                {"type": "content_end"},
            ],
            id="escaped-summary",
        ),
        pytest.param(
            b'data: {"type":"response.reasoning_summary_text.delta",'
            b'"delta":"thinking"}\n\n',
            [
                {"type": "reasoning", "text": "thinking"},
                {"type": "text", "text": "done"},
                {"type": "content_end"},
            ],
            id="missing-done-event",
        ),
        pytest.param(
            event({
                "type": "response.reasoning_summary_text.delta",
                "delta": "if a < b && c",
            }),
            [
                {"type": "reasoning", "text": "if a < b && c"},
                {"type": "text", "text": "done"},
                {"type": "content_end"},
            ],
            id="markup-summary",
        ),
    ],
)
def test_reasoning_summary_closes_before_response_text(
    summary_events, expected
):
    body = (
        summary_events
        + b'data: {"type":"response.output_text.delta","delta":"done"}\n\n'
        + COMPLETED_EVENT
    )

    assert stream_of(body) == expected


def test_response_text_stays_raw_in_events_and_output():
    message = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": SHELL_TEXT}],
    }
    body = (
        event({"type": "response.output_text.delta", "delta": SHELL_TEXT})
        + event({"type": "response.output_item.done", "item": message})
        + COMPLETED_EVENT
    )
    with serving(body) as endpoint:
        chunks, completed = drain(
            empty_response_stream(response_client(endpoint))
        )

    assert chunks == [
        {"type": "text", "text": SHELL_TEXT},
        {"type": "content_end"},
    ]
    assert completed["output"] == [message]


def test_response_events_preserve_characters_xml_cannot_represent():
    text = "<raw> & \x00\x1b\ud800"
    body = (
        event({"type": "response.output_text.delta", "delta": text})
        + COMPLETED_EVENT
    )
    with serving(body) as endpoint:
        chunks, _completed = drain(
            empty_response_stream(response_client(endpoint))
        )

    assert chunks[0] == {"type": "text", "text": text}


def test_incomplete_response_preserves_partial_output_and_usage():
    message = {
        "type": "message",
        "role": "assistant",
        "status": "incomplete",
        "content": [{"type": "output_text", "text": "partial"}],
    }
    body = event({"type": "response.output_text.delta", "delta": "partial"})
    body += event({
        "type": "response.incomplete",
        "response": {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [message],
            "usage": {"input_tokens": 12, "output_tokens": 17},
        },
    })
    with serving(body) as endpoint:
        chunks, completed = drain(
            empty_response_stream(response_client(endpoint))
        )

    assert chunks == [
        {"type": "text", "text": "partial"},
        {"type": "content_end"},
    ]
    assert completed["output"] == [message]
    assert completed["status"] == "incomplete"
    assert completed["incomplete_details"] == {"reason": "max_output_tokens"}
    assert completed["usage"]["output_tokens"] == 17


def test_changed_encrypted_reasoning_matches_and_keeps_streamed_value():
    streamed = {"type": "reasoning", "summary": [], "encrypted_content": "a"}
    completed = {**streamed, "encrypted_content": "b"}
    body = (
        b"data: "
        + json.dumps({
            "type": "response.output_item.done",
            "item": streamed,
        }).encode()
        + b"\n\ndata: "
        + json.dumps({
            "type": "response.completed",
            "response": {"id": "r", "output": [completed], "usage": None},
        }).encode()
        + b"\n\n"
    )

    response = completed_response_of(body)

    assert response["output"] == [streamed]
    assert response["usage"] is None


@pytest.mark.parametrize(
    ("response_fields", "totals"),
    [
        ({}, None),
        ({"usage": None}, None),
        ({"usage": {}}, None),
        ({"usage": {"output_tokens": 4}}, None),
        ({"usage": {"input_tokens": 0, "output_tokens": 0}}, (0, 0)),
    ],
)
def test_responses_normalizes_optional_usage(response_fields, totals):
    response = completed_response_of(
        event({
            "type": "response.completed",
            "response": {"output": [], **response_fields},
        })
    )

    if totals is None:
        assert response["usage"] is None
    else:
        assert (
            response["usage"]["input_tokens"],
            response["usage"]["output_tokens"],
        ) == totals


def test_responses_omits_reasoning_control_when_not_supported(responses_server):
    endpoint, received = responses_server
    with response_client(endpoint) as client:
        drain(empty_response_stream(client, effort=None))

    assert "reasoning" not in received.get(timeout=1)["payload"]


def test_codex_rejects_unsupported_output_token_limit(responses_server):
    endpoint, received = responses_server
    with Codex(
        FakeAuth(),
        {
            "endpoint": endpoint,
            "model": "test-model",
            "originator": "clive",
            "responses_beta": "response-test",
            "reasoning_effort": "medium",
        },
        "",
        None,
        retry_delays_seconds=RETRY_DELAYS_SECONDS,
        timeout_seconds=5,
        transport_options=http_transport(),
    ) as client:
        with pytest.raises(ValueError, match=r"Codex.*max_tokens"):
            list(
                client.stream_response([], cancel=Cancellation(), max_tokens=17)
            )

    assert received.empty()


def test_responses_prompt_cache_retention_is_sent_only_when_set(
    responses_server,
):
    endpoint, received = responses_server
    client = response_client(endpoint)
    drain(
        client.stream_text(
            cancel=Cancellation(),
            model="test-model",
            input_items=[],
            instructions="system prompt",
            reasoning_effort="medium",
            prompt_cache_retention="24h",
        )
    )
    assert received.get(timeout=1)["payload"]["prompt_cache_retention"] == "24h"
    drain(
        client.stream_text(
            cancel=Cancellation(),
            model="test-model",
            input_items=[],
            instructions="system prompt",
            reasoning_effort="medium",
        )
    )
    assert "prompt_cache_retention" not in received.get(timeout=1)["payload"]


def test_stream_response_is_stateless_and_yields_deltas(responses_server):
    endpoint, received = responses_server
    client = Codex(
        FakeAuth(),
        {
            "endpoint": endpoint,
            "model": "test-model",
            "originator": "clive",
            "responses_beta": "response-test",
            "reasoning_effort": "medium",
        },
        "system prompt",
        "session-cache-key",
        retry_delays_seconds=RETRY_DELAYS_SECONDS,
        timeout_seconds=5,
        transport_options=http_transport(),
    )
    conversation = [
        {"role": "user", "content": [{"type": "input_text", "text": "hello?"}]}
    ]
    client.set_model("changed-model")
    client.set_reasoning_effort("high")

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
    assert response["usage"] == {
        "input_tokens": 2600,
        "output_tokens": 180,
        "input_tokens_details": {"cached_tokens": 2000},
    }
    assert response["output"] == [
        {"type": "reasoning", "encrypted_content": "encrypted", "summary": []},
        {
            "type": "message",
            "role": "assistant",
            "phase": "final",
            "content": [{"type": "output_text", "text": "hello world"}],
        },
    ]
    received = received.get(timeout=1)
    assert received["payload"] == {
        "model": "changed-model",
        "include": ["reasoning.encrypted_content"],
        "instructions": "system prompt",
        "reasoning": {"effort": "high", "summary": "auto"},
        "input": conversation,
        "prompt_cache_key": "session-cache-key",
        "store": False,
        "stream": True,
    }
    received_headers = received["headers"]
    assert isinstance(received_headers, dict)
    headers = {name.lower(): value for name, value in received_headers.items()}
    assert headers["authorization"] == "Bearer token"
    assert headers["accept-encoding"] == "zstd"
    assert headers["content-encoding"] == "zstd"
    assert headers["session-id"] == "session-cache-key"
    assert "session_id" not in headers


def test_stream_response_merges_instructions_into_top_level_instructions(
    responses_server,
):
    endpoint, received = responses_server
    client = Codex(
        FakeAuth(),
        {
            "endpoint": endpoint,
            "model": "test-model",
            "originator": "clive",
            "responses_beta": "response-test",
            "reasoning_effort": "medium",
        },
        "system prompt",
        "session-cache-key",
        retry_delays_seconds=RETRY_DELAYS_SECONDS,
        timeout_seconds=5,
        transport_options=http_transport(),
    )
    conversation = [
        {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    ]
    stream = client.stream_response(
        conversation, cancel=Cancellation(), instructions="project instructions"
    )
    list(stream)
    payload = received.get(timeout=1)["payload"]
    assert payload["instructions"] == ("system prompt\n\nproject instructions")
    assert payload["input"] == conversation


def test_stream_response_enables_parallel_tool_calls(responses_server):
    endpoint, received = responses_server
    client = Codex(
        FakeAuth(),
        {
            "endpoint": endpoint,
            "model": "test-model",
            "originator": "clive",
            "responses_beta": "response-test",
            "reasoning_effort": "medium",
        },
        "system prompt",
        "session-cache-key",
        retry_delays_seconds=RETRY_DELAYS_SECONDS,
        timeout_seconds=5,
        transport_options=http_transport(),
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
        cancel=Cancellation(),
        tools=tools,
    )
    list(stream)

    received = received.get(timeout=1)
    assert received["payload"]["tools"] == tools
    assert received["payload"]["parallel_tool_calls"] is True


def test_codex_declares_tool_support():
    client = Codex(
        FakeAuth(),
        {
            "endpoint": "https://example.invalid",
            "model": "test-model",
            "originator": "clive",
            "responses_beta": "response-test",
            "reasoning_effort": "medium",
        },
        "system prompt",
        "session-cache-key",
        retry_delays_seconds=RETRY_DELAYS_SECONDS,
        timeout_seconds=5,
        transport_options=http_transport(),
    )

    assert client.supports_tools is True


def test_codex_identifies_its_origin_as_the_codex_cli(
    responses_server, tmp_path
):
    endpoint, received = responses_server
    config_path = tmp_path / "clive.toml"
    config_path.write_text('codex.responses_beta = "custom-beta"')

    with load_config(config_path, workspace=tmp_path) as config:
        assert config.codex.oauth["originator"] == "codex_cli_rs"
        client = Codex(
            FakeAuth(),
            {**config.codex.as_dict(), "endpoint": endpoint},
            "system prompt",
            "session-cache-key",
            retry_delays_seconds=RETRY_DELAYS_SECONDS,
            timeout_seconds=5,
            transport_options=http_transport(),
        )
        list(
            client.stream_response(
                [
                    {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "x"}],
                    }
                ],
                cancel=Cancellation(),
            )
        )

    sent = received.get(timeout=1)["headers"]
    headers = {name.lower(): value for name, value in sent.items()}
    assert headers["originator"] == "codex_cli_rs"
    assert headers["openai-beta"] == "custom-beta"


@pytest.fixture(params=[False, True], ids=["awaiting-headers", "first-token"])
def stalling_server(request):
    """A server that stalls before headers or before its first token."""
    started = threading.Event()
    release = threading.Event()
    send_headers = request.param

    class Handler(QuietHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if send_headers:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
            started.set()
            release.wait(timeout=30)

    with running_server(Handler, timeout=2) as url:
        try:
            yield f"{url}/responses", started
        finally:
            release.set()


def test_cancelling_abandons_a_stalled_request(stalling_server):
    endpoint, started = stalling_server
    cancel = Cancellation()
    stream = response_client(endpoint).stream_text(
        model="model",
        input_items=[],
        instructions="",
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

    # Far below the server's 30s stall: neither read waits it out. Before
    # headers, the socket must be reachable before the response exists.
    assert time.perf_counter() - start < 10


def test_cancelling_before_the_request_never_sends_it(responses_server):
    endpoint, received = responses_server
    cancel = Cancellation()
    cancel.cancel()
    stream = response_client(endpoint).stream_text(
        model="model",
        input_items=[],
        instructions="",
        reasoning_effort="low",
        cancel=cancel,
    )

    with pytest.raises(RequestCancelled):
        for _ in stream:
            pass

    assert received.empty()


def test_cancelling_leaves_response_close_to_reader_thread():
    class Peer:
        def __init__(self):
            self.shutdown_called = False

        def shutdown(self, _how):
            self.shutdown_called = True

    class Response:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    peer = Peer()
    response = Response()
    cancel = Cancellation()
    cancel.attach_socket(peer)
    cancel.attach(response)

    cancel.cancel()

    assert peer.shutdown_called
    assert not response.closed
