import io
import json
import queue
import struct
import threading
import tomllib
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from clive.providers.codex import Codex
from clive.providers.http import Cancellation
from clive.providers.http import RequestCancelled
from clive.providers.openai import OpenAIResponseError
from clive.providers.openai import ResponsesClient
from clive.providers.websocket_wire import ConnectionClosed
from clive.session.exchange import consume_response
from clive.session.rendering import ResponsePresentation
from tests.providers.http_support import running_server
from tests.providers.transcript_support import drain
from tests.providers.websocket_server import serve


@pytest.fixture
def transport_options():
    defaults = Path(__file__).parents[2] / "clive/default.toml"
    return {
        **tomllib.loads(defaults.read_text())["transport"],
        "mode": "websocket",
    }


@contextmanager
def socket_server(handler, *, process_request=None):
    with serve(
        handler,
        "127.0.0.1",
        0,
        open_timeout=2,
        close_timeout=2,
        process_request=process_request,
    ) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.socket.getsockname()[1]}/responses"
        finally:
            server.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()


@contextmanager
def websocket_client(handler, transport_options, *, retry_delays=(0,)):
    with (
        socket_server(handler) as endpoint,
        ResponsesClient(
            endpoint,
            {},
            retry_delays_seconds=retry_delays,
            timeout_seconds=3,
            transport_options=transport_options,
            websocket_supported=True,
        ) as client,
    ):
        yield client


def response_stream(
    client, items, *, instructions="", effort="low", cancel=None, **options
):
    return client.stream_text(
        cancel=Cancellation() if cancel is None else cancel,
        model="test",
        input_items=items,
        instructions=instructions,
        reasoning_effort=effort,
        **options,
    )


def send_response(connection, response_id, output, *, streamed=None):
    connection.send(
        json.dumps({
            "type": "response.created",
            "response": {"id": response_id},
        })
    )
    for item in output if streamed is None else streamed:
        connection.send(
            json.dumps({"type": "response.output_item.done", "item": item})
        )
    connection.send(
        json.dumps({
            "type": "response.completed",
            "response": {
                "id": response_id,
                "status": "completed",
                "output": output,
                "usage": {"input_tokens": 10, "output_tokens": 2},
            },
        })
    )


class Credentials:
    access_token = "test-token"
    account_id = "test-account"


class Auth:
    def valid_credentials(self):
        return Credentials()


def user(text):
    return {"role": "user", "content": [{"type": "input_text", "text": text}]}


def test_codex_real_history_uses_incremental_continuation(transport_options):
    requests = queue.Queue()
    reply = {
        "type": "function_call",
        "id": "fc_1",
        "call_id": "call_1",
        "name": "read",
        "arguments": '{"path":"example"}',
    }

    def handler(connection):
        try:
            for index in range(2):
                requests.put(json.loads(connection.recv(timeout=3)))
                send_response(
                    connection, f"r{index}", [reply] if index == 0 else []
                )
        except ConnectionClosed:
            pass

    with socket_server(handler) as endpoint:
        with Codex(
            Auth(),
            {
                "endpoint": endpoint,
                "originator": "test",
                "responses_beta": "response-test",
                "model": "test",
                "reasoning_effort": "low",
            },
            "instructions",
            "test-session",
            retry_delays_seconds=(0,),
            timeout_seconds=3,
            transport_options=transport_options,
        ) as client:
            conversation = [user("inspect")]
            _, completed = drain(
                client.stream_response(conversation, cancel=Cancellation())
            )
            # The real session loop removes output IDs before recording history.
            recorded = {
                key: value
                for key, value in completed["output"][0].items()
                if key != "id"
            }
            result = {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": "contents",
            }
            drain(
                client.stream_response(
                    [*conversation, recorded, result], cancel=Cancellation()
                )
            )
    first = requests.get(timeout=1)
    second = requests.get(timeout=1)
    assert first["type"] == "response.create"
    assert "stream" not in first
    assert "previous_response_id" not in first
    assert second["previous_response_id"] == "r0"
    assert second["input"] == [result]


def test_streamed_reasoning_is_continuation_baseline(transport_options):
    requests = queue.Queue()
    streamed = {
        "type": "reasoning",
        "id": "rs1",
        "summary": [],
        "encrypted_content": "streamed",
    }
    completed = {**streamed, "encrypted_content": "completed"}

    def handler(connection):
        requests.put(json.loads(connection.recv(timeout=3)))
        send_response(connection, "r0", [completed], streamed=[streamed])
        requests.put(json.loads(connection.recv(timeout=3)))
        send_response(connection, "r1", [])

    with websocket_client(handler, transport_options) as client:
        _, response = drain(response_stream(client, [user("one")]))
        item = {
            key: value
            for key, value in response["output"][0].items()
            if key != "id"
        }
        drain(response_stream(client, [user("one"), item, user("two")]))
    requests.get(timeout=1)
    second = requests.get(timeout=1)
    assert second["previous_response_id"] == "r0"
    assert second["input"] == [user("two")]


def test_websocket_non_transient_response_failure_is_not_retried(
    transport_options,
):
    requests = queue.Queue()

    def handler(connection):
        requests.put(json.loads(connection.recv(timeout=3)))
        connection.send(
            json.dumps({"type": "response.created", "response": {"id": "r0"}})
        )
        connection.send(
            json.dumps({
                "type": "response.failed",
                "response": {
                    "id": "r0",
                    "error": {"code": "invalid_prompt", "message": "failed"},
                },
            })
        )

    with websocket_client(handler, transport_options) as client:
        with pytest.raises(OpenAIResponseError):
            drain(response_stream(client, []))
    assert requests.get(timeout=1)["type"] == "response.create"
    assert requests.empty()


@pytest.mark.parametrize(
    "failure_event",
    [
        {
            "type": "error",
            "error": {
                "message": "Our servers are currently overloaded.",
                "type": "service_unavailable_error",
                "param": None,
                "code": "server_is_overloaded",
            },
        },
        {
            "type": "response.failed",
            "response": {
                "id": "r0",
                "error": {"code": "server_error", "message": "failed"},
            },
        },
    ],
)
def test_websocket_transient_failure_retries_before_output_text(
    transport_options, failure_event
):
    requests = queue.Queue()
    attempts = queue.Queue()
    attempts.put("fail")
    attempts.put("succeed")

    def handler(connection):
        requests.put(json.loads(connection.recv(timeout=3)))
        if attempts.get(timeout=3) == "fail":
            connection.send(
                json.dumps({
                    "type": "response.created",
                    "response": {"id": "r0"},
                })
            )
            connection.send(json.dumps(failure_event))
            return
        send_response(
            connection,
            "r0",
            [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "ok"}],
                }
            ],
        )

    with websocket_client(handler, transport_options) as client:
        _, response = drain(response_stream(client, [user("hello")]))
    assert response["id"] == "r0"
    assert requests.get(timeout=1)["type"] == "response.create"
    assert requests.get(timeout=1)["type"] == "response.create"
    assert requests.empty()


def test_websocket_transient_failure_after_output_text_is_not_retried(
    transport_options,
):
    requests = queue.Queue()

    def handler(connection):
        requests.put(json.loads(connection.recv(timeout=3)))
        connection.send(
            json.dumps({"type": "response.created", "response": {"id": "r0"}})
        )
        connection.send(
            json.dumps({
                "type": "response.output_text.delta",
                "delta": "partial",
            })
        )
        connection.send(
            json.dumps({
                "type": "error",
                "error": {
                    "message": "Our servers are currently overloaded.",
                    "type": "service_unavailable_error",
                    "param": None,
                    "code": "server_is_overloaded",
                },
            })
        )

    with websocket_client(handler, transport_options) as client:
        stream = response_stream(client, [user("hello")])
        assert next(stream) == {"type": "text", "text": "partial"}
        with pytest.raises(OpenAIResponseError):
            drain(stream)
    assert requests.get(timeout=1)["type"] == "response.create"
    assert requests.empty()


@pytest.mark.parametrize("status", ["completed", "incomplete", None])
@pytest.mark.parametrize("close_code", [1000, 1012])
def test_response_done_finishes_before_peer_close(
    transport_options, status, close_code
):
    output = [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "result"}],
        }
    ]

    def handler(connection):
        connection.recv(timeout=3)
        connection.send(
            json.dumps({
                "type": "response.created",
                "response": {"id": "r-done"},
            })
        )
        connection.send(
            json.dumps({
                "type": "response.output_text.delta",
                "delta": "result",
            })
        )
        connection.send(
            json.dumps({"type": "response.output_item.done", "item": output[0]})
        )
        response = {"id": "r-done", "output": output, "usage": None}
        if status is not None:
            response["status"] = status
        connection.send(
            json.dumps({"type": "response.done", "response": response})
        )
        connection._write_frame(8, struct.pack("!H", close_code))
        connection.abort()

    with websocket_client(handler, transport_options) as client:
        chunks, response = drain(response_stream(client, [user("hello")]))
    assert chunks[0] == {"type": "text", "text": "result"}
    assert response["id"] == "r-done"
    assert response.get("status") == status


@pytest.mark.parametrize(
    ("status", "error_type"),
    [
        ("failed", OpenAIResponseError),
        ("cancelled", RuntimeError),
        ("in_progress", RuntimeError),
    ],
)
def test_response_done_does_not_turn_failure_into_success(
    transport_options, status, error_type
):
    def handler(connection):
        connection.recv(timeout=3)
        connection.send(
            json.dumps({
                "type": "response.created",
                "response": {"id": "r-failed"},
            })
        )
        connection.send(
            json.dumps({
                "type": "response.done",
                "response": {
                    "id": "r-failed",
                    "status": status,
                    "output": [],
                    "error": {"code": "server_error", "message": "failed"},
                },
            })
        )

    with websocket_client(handler, transport_options) as client:
        with pytest.raises(error_type):
            drain(response_stream(client, []))


def test_auto_fallback_requires_unsupported_handshake(transport_options):
    requests = queue.Queue()
    options = {**transport_options, "mode": "auto"}

    # The same HTTP endpoint accepts POST SSE but rejects GET upgrades.
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            self.send_error(404)

        def do_POST(self):
            requests.put(
                json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            )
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

    with (
        running_server(Handler, timeout=3) as endpoint,
        ResponsesClient(
            endpoint,
            {},
            request_encoding="identity",
            retry_delays_seconds=(0,),
            timeout_seconds=3,
            transport_options=options,
            websocket_supported=True,
        ) as client,
    ):
        _, response = drain(response_stream(client, [user("hello")]))
    assert response["id"] == "r"
    assert requests.get(timeout=1)["input"] == [user("hello")]


def test_midstream_close_is_not_replayed_and_next_request_reconnects(
    transport_options,
):
    requests = queue.Queue()
    outcomes = queue.Queue()
    outcomes.put("close")
    outcomes.put("complete")

    def handler(connection):
        requests.put((connection, json.loads(connection.recv(timeout=3))))
        if outcomes.get(timeout=3) == "close":
            connection.send(
                json.dumps({
                    "type": "response.created",
                    "response": {"id": "r-failed"},
                })
            )
            connection.send(
                json.dumps({
                    "type": "response.output_text.delta",
                    "delta": "partial",
                })
            )
            connection.close()
        else:
            send_response(connection, "r-new", [])

    options = {**transport_options, "mode": "auto"}
    with websocket_client(handler, options) as client:
        stream = response_stream(client, [user("hello")])
        assert next(stream) == {"type": "text", "text": "partial"}
        with pytest.raises(ConnectionClosed):
            drain(stream)
        _, response = drain(
            response_stream(client, [user("hello"), user("continue")])
        )

    first_connection, _ = requests.get(timeout=1)
    second_connection, second = requests.get(timeout=1)
    assert second_connection is not first_connection
    assert second["input"] == [user("hello"), user("continue")]
    assert "previous_response_id" not in second
    assert response["id"] == "r-new"
    assert requests.empty()


def test_incomplete_websocket_preserves_raw_events_and_token_limit(
    transport_options,
):
    requests = queue.Queue()
    output = [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "partial"}],
        }
    ]

    def handler(connection):
        requests.put(json.loads(connection.recv(timeout=3)))
        connection.send(
            json.dumps({"type": "response.created", "response": {"id": "r0"}})
        )
        connection.send(
            json.dumps({
                "type": "response.output_text.delta",
                "delta": "partial",
            })
        )
        connection.send(
            json.dumps({
                "type": "response.incomplete",
                "response": {
                    "id": "r0",
                    "status": "incomplete",
                    "output": output,
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "usage": {"input_tokens": 1, "output_tokens": 3},
                },
            })
        )
        try:
            connection.recv(timeout=3)
        except ConnectionClosed:
            return

    with websocket_client(handler, transport_options) as client:
        chunks, response = drain(
            response_stream(client, [user("hello")], max_tokens=3)
        )
    assert chunks[0] == {"type": "text", "text": "partial"}
    assert response["status"] == "incomplete"
    assert response["usage"]["output_tokens"] == 3
    assert requests.get(timeout=1)["max_output_tokens"] == 3


@pytest.mark.parametrize("close_code", [None, 1001, 1011, 1012, 1013, 1014])
@pytest.mark.parametrize("partial", ["none", "text", "tool"])
def test_transient_close_retries_full_input_with_completed_tool_result(
    transport_options, close_code, partial
):
    requests = queue.Queue()
    stages = queue.Queue()
    for stage in ("seed", "interrupt", "recover"):
        stages.put(stage)
    call = {
        "type": "function_call",
        "call_id": "finished-call",
        "name": "run",
        "arguments": "{}",
    }
    result = {
        "type": "function_call_output",
        "call_id": "finished-call",
        "output": "command already completed",
    }

    def handler(connection):
        while True:
            requests.put(json.loads(connection.recv(timeout=3)))
            stage = stages.get(timeout=3)
            if stage == "seed":
                send_response(connection, "seed", [call])
                continue
            if stage == "recover":
                send_response(connection, "recovered", [])
                return
            if partial != "none":
                connection.send(
                    json.dumps({
                        "type": "response.created",
                        "response": {"id": "interrupted"},
                    })
                )
                event = (
                    {"type": "response.output_text.delta", "delta": "partial"}
                    if partial == "text"
                    else {
                        "type": "response.output_item.done",
                        "item": {**call, "call_id": "unfinished-call"},
                    }
                )
                connection.send(json.dumps(event))
            if close_code is not None:
                connection._write_frame(8, struct.pack("!H", close_code))
            connection.abort()
            return

    with websocket_client(handler, transport_options) as client:
        initial = [user("do work")]
        drain(response_stream(client, initial, instructions="instructions"))
        full_input = [*initial, call, result]
        chunks, response = drain(
            response_stream(client, full_input, instructions="instructions")
        )

    requests.get(timeout=1)
    incremental = requests.get(timeout=1)
    replay = requests.get(timeout=1)
    assert incremental["previous_response_id"] == "seed"
    assert incremental["input"] == [result]
    assert "previous_response_id" not in replay
    assert replay["input"] == full_input
    assert replay["instructions"] == "instructions"
    assert response["id"] == "recovered"
    assert response["output"] == []
    assert any(chunk["type"] == "notice" for chunk in chunks)
    if partial == "text":
        assert chunks[0] == {"type": "text", "text": "partial"}
        assert chunks[1] == {"type": "content_end"}


@pytest.mark.parametrize("delays", [(0,), (0, 0)])
def test_transient_close_exhausts_retry_budget(transport_options, delays):
    def handler(connection):
        connection.recv(timeout=3)
        connection._write_frame(8, struct.pack("!H", 1012))
        connection.abort()

    with websocket_client(
        handler, transport_options, retry_delays=delays
    ) as client:
        stream = response_stream(client, [])
        for _ in delays:
            assert next(stream)["type"] == "notice"
        with pytest.raises(ConnectionClosed) as failure:
            drain(stream)
    assert failure.value.close_code == 1012


def test_transient_response_and_close_share_retry_budget(transport_options):
    requests = queue.Queue()

    def handler(connection):
        connection.recv(timeout=3)
        requests.put(connection)
        if requests.qsize() == 1:
            connection.send(
                json.dumps({"type": "error", "error": {"code": "server_error"}})
            )
        else:
            connection._write_frame(8, struct.pack("!H", 1012))
            connection.abort()

    with websocket_client(handler, transport_options) as client:
        stream = response_stream(client, [], effort=None)
        with pytest.raises(ConnectionClosed) as failure:
            next(stream)
        assert failure.value.close_code == 1012
    assert requests.qsize() == 2


def test_retry_notice_separates_partial_response_in_terminal_and_journal(
    tmp_path,
):
    def response():
        yield {"type": "text", "text": "partial"}
        yield {"type": "notice", "text": "Reconnecting <provider> & retrying"}
        yield {"type": "text", "text": "complete"}
        return {"output": []}

    journal = tmp_path / "prefix.log"
    output = io.StringIO()
    with journal.open("w+b") as prefix_log:
        completed = consume_response(
            response(),
            ResponsePresentation(
                prefix_log, color=False, pygments_style=None, output=output
            ),
            Cancellation(),
        )
    assert completed == {"output": []}
    assert "partial\nReconnecting <provider> & retrying\ncomplete" in (
        output.getvalue()
    )
    assert "</response>\n<clive>Reconnecting" in journal.read_text()


def test_cancellation_stops_websocket_retry_wait(transport_options):
    def handler(connection):
        connection.recv(timeout=3)
        connection._write_frame(8, struct.pack("!H", 1012))
        connection.abort()

    cancel = Cancellation()
    with websocket_client(
        handler, transport_options, retry_delays=(300,)
    ) as client:
        stream = response_stream(client, [], cancel=cancel)
        assert next(stream)["type"] == "notice"
        cancel.cancel()
        with pytest.raises(RequestCancelled):
            drain(stream)
