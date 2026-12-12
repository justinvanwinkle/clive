import json
import queue
import threading
from contextlib import contextmanager

import pytest

from clive.providers.http import Cancellation
from clive.providers.http import RequestCancelled
from clive.providers.websocket import ResponsesWebSocketClient
from clive.providers.websocket import WebSocketUnavailable
from clive.providers.websocket_wire import ConnectionClosed
from clive.providers.websocket_wire import WebSocketUpgradeError
from tests.providers.websocket_server import serve


def options(**overrides):
    return {
        "websocket_compression": True,
        "websocket_responses_beta": "socket-test",
        "websocket_compression_level": 4,
        "websocket_connect_timeout_seconds": 2,
        "websocket_close_timeout_seconds": 1,
        "websocket_max_age_seconds": 300,
        "websocket_max_message_bytes": 1048576,
        **overrides,
    }


def payload(items, **overrides):
    return {
        "model": "test",
        "input": items,
        "store": False,
        "stream": True,
        **overrides,
    }


def completion(response_id, output=()):
    return [
        {"type": "response.created", "response": {"id": response_id}},
        {
            "type": "response.completed",
            "response": {"id": response_id, "output": list(output)},
        },
    ]


class ResponsesServer:
    def __init__(self, replies):
        self.replies = queue.Queue()
        for reply in replies:
            self.replies.put(reply)
        self.requests = queue.Queue()

    def handle(self, connection):
        try:
            while True:
                request = json.loads(connection.recv(timeout=5))
                self.requests.put((connection, request))
                reply = self.replies.get(timeout=5)
                if reply is None:
                    connection.close()
                    return
                if callable(reply):
                    reply(connection)
                    continue
                for event in reply:
                    connection.send(json.dumps(event))
        except ConnectionClosed:
            return


@contextmanager
def server_for(replies, **kwargs):
    responses = ResponsesServer(replies)
    with serve(
        responses.handle,
        "127.0.0.1",
        0,
        open_timeout=2,
        close_timeout=1,
        **kwargs,
    ) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield (
                responses,
                f"http://127.0.0.1:{server.socket.getsockname()[1]}/responses",
            )
        finally:
            server.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()


def events(client, request, *, headers=None, timeout=2, cancel):
    with client.request(request, headers or {}, timeout, cancel) as (
        stream,
        accept,
    ):
        result = []
        for event in stream:
            result.append(event)
            if event["type"] == "response.completed":
                accept()
        return result


def test_continuation_sends_new_input_and_reuses_compression_context():
    user = {"role": "user", "content": "start"}
    output = {
        "type": "function_call",
        "call_id": "call",
        "name": "read",
        "arguments": "{}",
    }
    result = {
        "type": "function_call_output",
        "call_id": "call",
        "output": "done",
    }
    with server_for([completion("one", [output]), completion("two")]) as (
        server,
        url,
    ):
        client = ResponsesWebSocketClient(url, options=options())
        try:
            events(client, payload([user]), cancel=Cancellation())
            events(
                client, payload([user, output, result]), cancel=Cancellation()
            )
            first_connection, first = server.requests.get(timeout=2)
            next_connection, second = server.requests.get(timeout=2)
            assert next_connection is first_connection
            assert first["type"] == "response.create"
            assert "stream" not in first
            assert second["previous_response_id"] == "one"
            assert second["input"] == [result]
            extension = first_connection.compression
            assert extension is not None
            assert not extension.local_no_context_takeover
            assert not extension.remote_no_context_takeover
        finally:
            client.close()


@pytest.mark.parametrize("change", ["prefix", "options", "headers"])
def test_changed_conversation_options_or_headers_send_full_input(change):
    original = {"role": "user", "content": "original"}
    with server_for([completion("one"), completion("two")]) as (server, url):
        client = ResponsesWebSocketClient(url, options=options())
        try:
            events(client, payload([original]), cancel=Cancellation())
            request = payload([original, {"role": "user", "content": "next"}])
            headers = {}
            if change == "prefix":
                original["content"] = "edited"
            elif change == "options":
                request["model"] = "different"
            else:
                headers = {"Authorization": "Bearer changed"}
            events(client, request, cancel=Cancellation(), headers=headers)
            first_connection, _ = server.requests.get(timeout=2)
            second_connection, second = server.requests.get(timeout=2)
            assert "previous_response_id" not in second
            assert second["input"] == request["input"]
            if change == "headers":
                assert first_connection is not second_connection
        finally:
            client.close()


def test_compression_off_sends_no_extension():
    with server_for([completion("one")]) as (server, url):
        client = ResponsesWebSocketClient(
            url, options=options(websocket_compression=False)
        )
        try:
            events(client, payload([]), cancel=Cancellation())
            connection, _ = server.requests.get(timeout=2)
            assert connection.compression is None
            assert "Sec-WebSocket-Extensions" not in connection.request_headers
            assert connection.request_headers["OpenAI-Beta"] == "socket-test"
        finally:
            client.close()


def test_continuation_matches_journal_without_response_item_ids():
    item = {
        "type": "reasoning",
        "id": "reasoning-id",
        "summary": [],
        "encrypted_content": "streamed-ciphertext",
    }
    done = completion(
        "one", [{**item, "encrypted_content": "different-at-completion"}]
    )
    done.insert(1, {"type": "response.output_item.done", "item": item})
    with server_for([done, completion("two")]) as (server, url):
        client = ResponsesWebSocketClient(url, options=options())
        try:
            first = {"role": "user", "content": "start"}
            events(client, payload([first]), cancel=Cancellation())
            journal_item = {
                key: value for key, value in item.items() if key != "id"
            }
            events(
                client,
                payload([
                    first,
                    journal_item,
                    {"role": "user", "content": "next"},
                ]),
                cancel=Cancellation(),
            )
            server.requests.get(timeout=2)
            _, second = server.requests.get(timeout=2)
            assert second["previous_response_id"] == "one"
            assert second["input"] == [{"role": "user", "content": "next"}]
        finally:
            client.close()


def test_inherited_instructions_omitted_only_on_incremental_requests():
    with server_for([completion("one"), completion("two")]) as (server, url):
        client = ResponsesWebSocketClient(
            url, options=options(), continuation_inherits_instructions=True
        )
        try:
            first = payload(
                [{"role": "user", "content": "start"}],
                instructions="instructions",
            )
            events(client, first, cancel=Cancellation())
            events(
                client,
                payload(
                    [*first["input"], {"role": "user", "content": "next"}],
                    instructions="instructions",
                ),
                cancel=Cancellation(),
            )
            assert (
                server.requests.get(timeout=2)[1]["instructions"]
                == "instructions"
            )
            second = server.requests.get(timeout=2)[1]
            assert second["previous_response_id"] == "one"
            assert "instructions" not in second
        finally:
            client.close()


def test_receive_timeout_discards_connection():
    def stalled(connection):
        with pytest.raises(ConnectionClosed):
            connection.recv(timeout=2)

    with server_for([stalled, completion("two")]) as (server, url):
        client = ResponsesWebSocketClient(url, options=options())
        try:
            with pytest.raises(TimeoutError):
                events(client, payload([]), cancel=Cancellation(), timeout=0.05)
            events(client, payload([]), cancel=Cancellation())
            first_connection, _ = server.requests.get(timeout=2)
            second_connection, _ = server.requests.get(timeout=2)
            assert first_connection is not second_connection
        finally:
            client.close()


def test_closed_client_cannot_reopen():
    with server_for([]) as (server, url):
        client = ResponsesWebSocketClient(url, options=options())
        client.close()
        with pytest.raises(RuntimeError, match="closed"):
            events(client, payload([]), cancel=Cancellation())
        assert server.requests.empty()


class AdvancingClock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now


def test_connection_age_rotates_and_discards_previous_response():
    clock = AdvancingClock()
    with server_for([completion("one"), completion("two")]) as (server, url):
        client = ResponsesWebSocketClient(url, options=options(), clock=clock)
        try:
            original = {"role": "user", "content": "start"}
            events(client, payload([original]), cancel=Cancellation())
            clock.now = 300
            events(
                client,
                payload([original, {"role": "user", "content": "next"}]),
                cancel=Cancellation(),
            )
            first_connection, _ = server.requests.get(timeout=2)
            second_connection, second = server.requests.get(timeout=2)
            assert first_connection is not second_connection
            assert "previous_response_id" not in second
        finally:
            client.close()


def test_missing_previous_response_retry_is_bounded():
    missing = [
        {"type": "error", "error": {"code": "previous_response_not_found"}}
    ]
    with server_for([completion("one"), missing, missing]) as (server, url):
        client = ResponsesWebSocketClient(url, options=options())
        try:
            original = {"role": "user", "content": "start"}
            events(client, payload([original]), cancel=Cancellation())
            with pytest.raises(
                RuntimeError, match="previous_response_not_found"
            ):
                events(
                    client,
                    payload([original, {"role": "user", "content": "next"}]),
                    cancel=Cancellation(),
                )
            submitted = [server.requests.get(timeout=2)[1] for _ in range(3)]
            assert "previous_response_id" in submitted[1]
            assert "previous_response_id" not in submitted[2]
            assert server.requests.empty()
        finally:
            client.close()


def test_missing_state_error_after_output_does_not_replay():
    partial = [
        {"type": "response.created", "response": {"id": "two"}},
        {"type": "response.output_text.delta", "delta": "already emitted"},
        {"type": "error", "error": {"code": "previous_response_not_found"}},
    ]
    with server_for([completion("one"), partial]) as (server, url):
        client = ResponsesWebSocketClient(url, options=options())
        try:
            original = {"role": "user", "content": "start"}
            events(client, payload([original]), cancel=Cancellation())
            with pytest.raises(
                RuntimeError, match="previous_response_not_found"
            ):
                events(
                    client,
                    payload([original, {"role": "user", "content": "next"}]),
                    cancel=Cancellation(),
                )
            server.requests.get(timeout=2)
            assert (
                server.requests.get(timeout=2)[1]["previous_response_id"]
                == "one"
            )
            assert server.requests.empty()
        finally:
            client.close()


def test_interleaved_callers_serialize_complete_responses():
    with server_for([completion("one"), completion("two")]) as (server, url):
        client = ResponsesWebSocketClient(url, options=options())
        result = queue.Queue()
        started = threading.Event()

        def consume():
            started.set()
            try:
                result.put(events(client, payload([]), cancel=Cancellation()))
            except Exception as error:
                result.put(error)

        worker = threading.Thread(target=consume, daemon=True)
        try:
            with client.request(payload([]), {}, 2, Cancellation()) as (
                stream,
                accept,
            ):
                assert next(stream)["type"] == "response.created"
                worker.start()
                assert started.wait(timeout=2)
                assert next(stream)["type"] == "response.completed"
                accept()
                # Exiting the context, not another pull, releases the slot.
            second = result.get(timeout=3)
            assert not isinstance(second, Exception)
            assert second[-1]["response"]["id"] == "two"
            first_connection, _ = server.requests.get(timeout=2)
            second_connection, _ = server.requests.get(timeout=2)
            assert first_connection is second_connection
        finally:
            client.close()
            if started.is_set():
                worker.join(timeout=3)
                assert not worker.is_alive()


class ObservableCancellation(Cancellation):
    def __init__(self):
        super().__init__()
        self.registered = threading.Event()

    @contextmanager
    def blocking_on(self, resource):
        with super().blocking_on(resource):
            self.registered.set()
            yield resource


def test_cancellation_interrupts_waiting_for_another_request():
    with server_for([completion("one")]) as (server, url):
        client = ResponsesWebSocketClient(url, options=options())
        cancel = ObservableCancellation()
        result = queue.Queue()

        def consume():
            try:
                result.put(
                    events(client, payload([]), timeout=300, cancel=cancel)
                )
            except Exception as error:
                result.put(error)

        worker = threading.Thread(target=consume, daemon=True)
        try:
            with client.request(payload([]), {}, 2, Cancellation()) as (
                stream,
                accept,
            ):
                assert next(stream)["type"] == "response.created"
                worker.start()
                assert cancel.registered.wait(timeout=2)
                cancel.cancel()
                assert isinstance(result.get(timeout=2), RequestCancelled)
                # The queued cancellation must not disturb the active request.
                assert next(stream)["type"] == "response.completed"
                accept()
                assert next(stream, None) is None
            assert (
                server.requests.get(timeout=2)[1]["type"] == "response.create"
            )
            assert server.requests.empty()
        finally:
            client.close()
            if worker.ident is not None:
                worker.join(timeout=3)
                assert not worker.is_alive()


@pytest.mark.parametrize("terminal_action", ["cancel", "close"])
def test_terminal_acknowledgment_does_not_commit_after_interruption(
    terminal_action,
):
    with server_for([completion("one")]) as (_, url):
        client = ResponsesWebSocketClient(url, options=options())
        cancel = Cancellation()
        try:
            with client.request(payload([]), {}, 2, cancel) as (stream, accept):
                assert next(stream)["type"] == "response.created"
                assert next(stream)["type"] == "response.completed"
                if terminal_action == "cancel":
                    cancel.cancel()
                    with pytest.raises(RequestCancelled):
                        accept()
                else:
                    client.close()
                    with pytest.raises(RuntimeError, match="closed"):
                        accept()
        finally:
            client.close()


@pytest.mark.parametrize(
    "invalid",
    [
        {"type": "response.created", "response": {"id": "duplicate"}},
        {
            "type": "response.completed",
            "response": {"id": "other", "output": []},
        },
        {
            "type": "response.output_text.delta",
            "response_id": "other",
            "delta": "bad",
        },
    ],
)
def test_response_identity_changes_fail(invalid):
    reply = [completion("one")[0], invalid]
    with server_for([reply]) as (_, url):
        client = ResponsesWebSocketClient(url, options=options())
        try:
            with pytest.raises(RuntimeError):
                events(client, payload([]), cancel=Cancellation())
        finally:
            client.close()


def test_incomplete_response_terminates_without_waiting_for_more_events():
    reply = [
        completion("one")[0],
        {"type": "response.incomplete", "response": {"id": "one"}},
    ]
    with server_for([reply, completion("two")]) as (server, url):
        client = ResponsesWebSocketClient(url, options=options())
        try:
            assert (
                events(client, payload([]), cancel=Cancellation())[-1]["type"]
                == "response.incomplete"
            )
            events(client, payload([]), cancel=Cancellation())
            first_connection, _ = server.requests.get(timeout=2)
            second_connection, second = server.requests.get(timeout=2)
            assert first_connection is not second_connection
            assert "previous_response_id" not in second
        finally:
            client.close()


def test_duplicate_response_headers_preserve_provider_limits():
    def extra_headers(_connection, _request, response):
        response.headers["Set-Cookie"] = "one=value"
        response.headers["Set-Cookie"] = "two=value"
        response.headers["x-ratelimit-remaining"] = "3"
        return response

    with server_for([completion("one")], process_response=extra_headers) as (
        _,
        url,
    ):
        client = ResponsesWebSocketClient(url, options=options())
        try:
            events(client, payload([]), cancel=Cancellation())
            assert client.provider_limits["x-ratelimit-remaining"] == "3"
        finally:
            client.close()


def test_missing_previous_response_replays_full_once():
    missing = [
        {
            "type": "error",
            "error": {
                "code": "previous_response_not_found",
                "message": "expired",
            },
        }
    ]
    with server_for([completion("one"), missing, completion("two")]) as (
        server,
        url,
    ):
        client = ResponsesWebSocketClient(url, options=options())
        try:
            first = payload([{"role": "user", "content": "first"}])
            events(client, first, cancel=Cancellation())
            second = payload([
                *first["input"],
                {"role": "user", "content": "second"},
            ])
            events(client, second, cancel=Cancellation())
            requests = [server.requests.get(timeout=2)[1] for _ in range(3)]
            assert requests[1]["previous_response_id"] == "one"
            assert "previous_response_id" not in requests[2]
            assert requests[2]["input"] == second["input"]
        finally:
            client.close()


def test_disconnect_after_submission_does_not_replay():
    with server_for([None]) as (server, url):
        client = ResponsesWebSocketClient(url, options=options())
        try:
            with pytest.raises(ConnectionClosed):
                events(client, payload([]), cancel=Cancellation())
            assert (
                server.requests.get(timeout=2)[1]["type"] == "response.create"
            )
            assert server.requests.empty()
        finally:
            client.close()


@pytest.mark.parametrize("drain", [False, True])
def test_unvalidated_completion_discards_connection_and_continuation(drain):
    with server_for([completion("one"), completion("two")]) as (server, url):
        client = ResponsesWebSocketClient(url, options=options())
        try:
            request = payload([{"role": "user", "content": "start"}])
            with client.request(request, {}, 2, Cancellation()) as (
                stream,
                _accept,
            ):
                assert next(stream)["type"] == "response.created"
                assert next(stream)["type"] == "response.completed"
                if drain:
                    assert next(stream, None) is None
            events(client, request, cancel=Cancellation())
            first_connection, _ = server.requests.get(timeout=2)
            second_connection, second = server.requests.get(timeout=2)
            assert first_connection is not second_connection
            assert "previous_response_id" not in second
        finally:
            client.close()


def test_cancellation_interrupts_receive():
    ready = threading.Event()
    cancelled = threading.Event()

    def stalled(connection):
        ready.set()
        try:
            connection.recv(timeout=3)
        except ConnectionClosed:
            return

    with server_for([stalled]) as (_, url):
        client = ResponsesWebSocketClient(url, options=options())
        cancel = Cancellation()

        def consume():
            try:
                events(client, payload([]), cancel=cancel)
            except RequestCancelled:
                cancelled.set()

        worker = threading.Thread(target=consume, daemon=True)
        worker.start()
        try:
            assert ready.wait(timeout=2)
            cancel.cancel()
            assert cancelled.wait(timeout=2)
        finally:
            client.close()
            worker.join(timeout=3)
            assert not worker.is_alive()


@pytest.mark.parametrize("status", [400, 404, 401, 403])
def test_upgrade_rejection_distinguishes_unsupported_from_authentication(
    status,
):
    def reject(connection, _request):
        return connection.respond(status, "rejected")

    with server_for([], process_request=reject) as (_, url):
        client = ResponsesWebSocketClient(url, options=options())
        try:
            if status == 404:
                with pytest.raises(WebSocketUnavailable):
                    events(client, payload([]), cancel=Cancellation())
            else:
                with pytest.raises(WebSocketUpgradeError):
                    events(client, payload([]), cancel=Cancellation())
        finally:
            client.close()
