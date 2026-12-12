import copy
import json
import logging
import socket
import threading
import time
from contextlib import closing
from contextlib import contextmanager
from contextlib import suppress
from functools import partial
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

from clive.constants import LOOPBACK_HOSTS
from clive.constants import WEBSOCKET_TERMINAL_EVENTS
from clive.constants import WEBSOCKET_UNSUPPORTED_STATUSES
from clive.providers.content import replay_output_item
from clive.providers.http import ProviderLimits
from clive.providers.http import RequestCancelled
from clive.providers.stream import check_cancelled
from clive.providers.websocket_wire import connect_websocket
from clive.providers.websocket_wire import WebSocketConnection
from clive.providers.websocket_wire import WebSocketUpgradeError

log = logging.getLogger(__name__)


class WebSocketUnavailable(RuntimeError):
    """The endpoint rejected the upgrade before any generation was sent."""


class ProviderWebSocketError(RuntimeError):
    def __init__(self, error):
        super().__init__(f"Provider WebSocket error: {error}")
        self.error = error


class WebSocketInterruption:
    def __init__(self, notify_waiters):
        self._lock = threading.Lock()
        self._connection: WebSocketConnection | None = None
        self._socket = None
        self._interrupted = False
        self._notify_waiters = notify_waiters

    def attach(self, connection):
        with self._lock:
            self._connection = connection
            interrupted = self._interrupted
        if interrupted:
            connection.abort()

    def attach_socket(self, peer):
        with self._lock:
            self._connection = None
            self._socket = peer
            interrupted = self._interrupted
        if interrupted:
            self._abort_socket(peer)

    def interrupt(self):
        with self._lock:
            self._interrupted = True
            connection = self._connection
            peer = self._socket
        self._notify_waiters()
        if connection is not None:
            connection.abort()
        elif peer is not None:
            self._abort_socket(peer)

    def _abort_socket(self, peer):
        with suppress(OSError):
            peer.shutdown(socket.SHUT_RDWR)
        peer.close()


class TerminalAcceptance:
    def __init__(self):
        self._commit = None
        self.accepted = False

    def offer(self, commit):
        self._commit = commit

    def accept(self):
        if self._commit is None:
            message = "No completed WebSocket response to accept"
            raise RuntimeError(message)
        self._commit()
        self._commit = None
        self.accepted = True

    def close(self):
        self._commit = None


class ResponsesWebSocketClient:
    def __init__(
        self,
        endpoint,
        *,
        options,
        recorder=None,
        continuation_supported=True,
        continuation_inherits_instructions=False,
        clock=time.monotonic,
    ):
        parts = urlsplit(endpoint)
        if parts.scheme in {"http", "ws"} and parts.hostname in LOOPBACK_HOSTS:
            scheme = "ws"
        elif parts.scheme in {"https", "wss"}:
            scheme = "wss"
        else:
            message = "WebSocket endpoint must use TLS or loopback HTTP"
            raise ValueError(message)
        self._url = urlunsplit(parts._replace(scheme=scheme))
        self._options = dict(options)
        self._recorder = recorder
        self._clock = clock
        self._continuation_supported = continuation_supported
        self._continuation_inherits_instructions = (
            continuation_inherits_instructions
        )
        self._state_lock = threading.Lock()
        self._request_condition = threading.Condition(self._state_lock)
        self._busy = False
        self._limits = ProviderLimits()
        self._connection: WebSocketConnection | None = None
        self._active_request: WebSocketInterruption | None = None
        self._headers = None
        self._opened_at = 0.0
        self._closed = False
        self._continuation = None

    @property
    def provider_limits(self):
        return self._limits.snapshot()

    def close(self):
        with self._request_condition:
            self._closed = True
            active = self._active_request
            connection = self._connection
            self._connection = None
            self._continuation = None
            self._request_condition.notify_all()
        if active is not None:
            active.interrupt()
        if connection is not None:
            connection.close()

    @contextmanager
    def request(self, payload, headers, timeout, cancel):
        terminal = TerminalAcceptance()
        events = self._events(payload, headers, timeout, cancel, terminal)
        with closing(events):
            yield events, terminal.accept

    def _events(self, payload, headers, timeout, cancel, terminal):
        check_cancelled(cancel)
        interruption = WebSocketInterruption(self._notify_waiters)
        acquired = False
        phase = "waiting_for_request_slot"
        response_id = None
        last_event = None
        started = None
        try:
            with cancel.blocking_on(interruption):
                self._acquire_request(interruption, timeout, cancel)
                acquired = True
                check_cancelled(cancel)
                # Snapshot caller-owned containers before retaining any prefix.
                body = copy.deepcopy(payload)
                for excluded in (
                    "stream",
                    "stream_options",
                    "background",
                    "previous_response_id",
                ):
                    body.pop(excluded, None)
                request_headers = {}
                for key, value in headers.items():
                    if key.lower() == "openai-beta":
                        continue
                    request_headers[key] = value
                request_headers["OpenAI-Beta"] = self._options[
                    "websocket_responses_beta"
                ]
                phase = "acquiring_connection"
                connection = self._acquire(request_headers, interruption)
                check_cancelled(cancel)
                request = self._request(body)
                for attempt in range(2):
                    response_id = None
                    last_event = None
                    output_items = []
                    saw_output = False
                    self._record(request, request_headers)
                    started = self._clock()
                    phase = "sending_request"
                    connection.send(
                        json.dumps(
                            {**request, "type": "response.create"},
                            separators=(",", ":"),
                        ),
                        timeout=timeout,
                    )
                    phase = "waiting_for_response"
                    first_event = True
                    while True:
                        check_cancelled(cancel)
                        event = json.loads(connection.recv(timeout=timeout))
                        if not isinstance(event, dict) or not isinstance(
                            event.get("type"), str
                        ):
                            message = "Invalid provider WebSocket event"
                            raise RuntimeError(message)
                        if first_event:
                            log.info(
                                "provider WebSocket first event elapsed_ms=%d",
                                int((self._clock() - started) * 1000),
                            )
                            first_event = False
                        kind = event["type"]
                        last_event = kind
                        phase = "receiving_response"
                        if kind == "response.done":
                            status = event["response"].get("status")
                            if status is not None and (
                                not isinstance(status, str)
                                or status
                                not in {"completed", "incomplete", "failed"}
                            ):
                                message = (
                                    "Unexpected response.done status: "
                                    f"{status!r}"
                                )
                                raise RuntimeError(message)
                            if status in {"incomplete", "failed"}:
                                kind = f"response.{status}"
                            else:
                                kind = "response.completed"
                            event["type"] = kind
                        if kind in {"error", "response.failed"}:
                            if kind == "error":
                                error = event.get("error", {})
                            else:
                                error = event.get("response", {}).get(
                                    "error", {}
                                )
                            stale_continuation = (
                                isinstance(error, dict)
                                and error.get("code")
                                == "previous_response_not_found"
                                and "previous_response_id" in request
                                and attempt == 0
                                and not saw_output
                            )
                            if stale_continuation:
                                self._discard()
                                connection = self._acquire(
                                    request_headers, interruption
                                )
                                check_cancelled(cancel)
                                request = body
                                break
                            if kind == "error":
                                raise ProviderWebSocketError(error)
                        if kind.startswith("response."):
                            response_id = _response_identity(event, response_id)
                        if kind == "response.output_item.done":
                            output_items.append(event["item"])
                        if kind.startswith((
                            "response.output",
                            "response.reasoning",
                        )):
                            saw_output = True
                        if kind == "response.completed":
                            terminal.offer(
                                partial(
                                    self._remember,
                                    body,
                                    event["response"],
                                    output_items,
                                    response_id,
                                    cancel,
                                )
                            )
                        yield event
                        if kind in WEBSOCKET_TERMINAL_EVENTS:
                            return
        except Exception as error:
            if cancel.is_cancelled:
                raise RequestCancelled from error
            if started is None:
                elapsed_ms = None
            else:
                elapsed_ms = int((self._clock() - started) * 1000)
            log.warning(
                "provider WebSocket request failed phase=%s response_id=%s "
                "last_event=%s elapsed_ms=%s error=%s",
                phase,
                response_id,
                last_event,
                elapsed_ms,
                error,
            )
            raise
        finally:
            if acquired:
                try:
                    terminal.close()
                    if not terminal.accepted:
                        self._discard()
                finally:
                    with self._request_condition:
                        self._active_request = None
                        self._busy = False
                        self._request_condition.notify_all()

    def _acquire_request(self, interruption, timeout, cancel):
        deadline = time.monotonic() + timeout
        with self._request_condition:
            while self._busy:
                check_cancelled(cancel)
                if self._closed:
                    message = "Provider WebSocket client is closed"
                    raise RuntimeError(message)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    message = "Timed out waiting for the provider WebSocket"
                    raise TimeoutError(message)
                self._request_condition.wait(timeout=remaining)
            check_cancelled(cancel)
            if self._closed:
                message = "Provider WebSocket client is closed"
                raise RuntimeError(message)
            self._busy = True
            self._active_request = interruption

    def _notify_waiters(self):
        with self._request_condition:
            self._request_condition.notify_all()

    def _remember(self, body, completed, streamed, response_id, cancel):
        output = [
            replay_output_item(item) for item in streamed or completed["output"]
        ]
        if self._continuation_supported:
            snapshot = copy.deepcopy((body, output, response_id))
        else:
            snapshot = None
        with self._state_lock:
            check_cancelled(cancel)
            if self._closed:
                message = "Provider WebSocket client is closed"
                raise RuntimeError(message)
            self._continuation = snapshot

    def _request(self, body):
        with self._state_lock:
            previous = self._continuation
        if previous is None:
            return body
        old_request, output, response_id = previous
        old_options = {
            key: value for key, value in old_request.items() if key != "input"
        }
        new_options = {
            key: value for key, value in body.items() if key != "input"
        }
        baseline = [*old_request["input"], *output]
        current = body["input"]
        if (
            response_id
            and old_options == new_options
            and len(current) > len(baseline)
            and current[: len(baseline)] == baseline
        ):
            incremental = {
                **body,
                "input": current[len(baseline) :],
                "previous_response_id": response_id,
            }
            if self._continuation_inherits_instructions:
                incremental.pop("instructions", None)
            return incremental
        return body

    def _acquire(self, headers, interruption):
        with self._state_lock:
            if self._closed:
                message = "Provider WebSocket client is closed"
                raise RuntimeError(message)
            connection = self._connection
        if connection is not None:
            if (
                connection.is_open
                and self._headers == headers
                and self._clock() - self._opened_at
                < self._options["websocket_max_age_seconds"]
            ):
                interruption.attach(connection)
                return connection
            self._discard()
        try:
            connection = connect_websocket(
                self._url,
                headers,
                timeout=self._options["websocket_connect_timeout_seconds"],
                close_timeout=self._options["websocket_close_timeout_seconds"],
                max_message_bytes=self._options["websocket_max_message_bytes"],
                compression=self._options["websocket_compression"],
                compression_level=self._options["websocket_compression_level"],
                on_socket=interruption.attach_socket,
            )
        except WebSocketUpgradeError as error:
            self._limits.capture(error.headers)
            if error.status in WEBSOCKET_UNSUPPORTED_STATUSES:
                message = (
                    "Provider WebSocket upgrade is unavailable: "
                    f"HTTP {error.status}"
                )
                raise WebSocketUnavailable(message) from error
            raise
        interruption.attach(connection)
        with self._state_lock:
            closed = self._closed
            if not closed:
                self._connection = connection
        if closed:
            connection.close()
            message = "Provider WebSocket client is closed"
            raise RuntimeError(message)
        self._headers = dict(headers)
        self._opened_at = self._clock()
        self._limits.capture(connection.headers)
        log.info(
            "provider WebSocket connected compression=%s",
            connection.negotiated_extensions or "none",
        )
        return connection

    def _discard(self):
        with self._state_lock:
            self._continuation = None
            connection = self._connection
            self._connection = None
        if connection is not None:
            connection.close()

    def _record(self, request, headers):
        if self._recorder is not None:
            self._recorder.record(
                transport=self._url,
                payload={**request, "type": "response.create"},
                headers=headers,
            )


def _response_identity(event, current):
    response = event.get("response", {})
    identity = response.get("id")
    kind = event["type"]
    if kind == "response.created":
        if current is not None or not isinstance(identity, str) or not identity:
            message = "Invalid or duplicate WebSocket response.created"
            raise RuntimeError(message)
        return identity
    if current is None:
        message = f"WebSocket {kind} arrived before response.created"
        raise RuntimeError(message)
    if identity is not None and identity != current:
        message = "Provider WebSocket response ID changed during execution"
        raise RuntimeError(message)
    if event.get("response_id", current) != current:
        message = "Provider WebSocket event belongs to a different response"
        raise RuntimeError(message)
    return current
