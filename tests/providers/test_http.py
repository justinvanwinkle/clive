import logging
import socket
import ssl
from contextlib import contextmanager
from http.client import BadStatusLine
from http.client import RemoteDisconnected
from urllib.error import URLError
from urllib.request import Request

import pytest

from clive.providers.http import Cancellation
from clive.providers.http import external_http_response
from clive.providers.http import HttpError
from clive.providers.http import PersistentJsonStreamClient
from clive.providers.http import RequestCancelled


def _scripted_open(outcomes, attempts):
    @contextmanager
    def open_once(**request):
        attempts.append(request)
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        yield outcome

    return open_once


class Response:
    def __init__(self, headers):
        self.headers = headers


def test_external_http_log_contains_metadata_but_not_url_credentials(
    monkeypatch, caplog
):
    class LoggedResponse:
        status = 204
        headers = {"X-Request-Id": "request-7"}

        def __enter__(self):
            return self

        def __exit__(self, *_exception):
            pass

    def open_logged(_request, *, timeout):
        assert timeout == 3
        return LoggedResponse()

    monkeypatch.setattr("clive.providers.http.urlopen", open_logged)
    request = Request(
        "https://user:password@example.com/path?access_token=secret"
    )

    with caplog.at_level(logging.INFO, logger="clive.providers.http"):
        with external_http_response(request, timeout=3):
            pass

    messages = "\n".join(caplog.messages)
    assert "method=GET" in messages
    assert "url=https://example.com/path" in messages
    assert "status=204" in messages
    assert "request_id=request-7" in messages
    assert "password" not in messages
    assert "secret" not in messages


def test_external_http_failure_log_keeps_response_metadata(monkeypatch, caplog):
    class FailedResponse:
        status = 200
        headers = {"X-Request-Id": "request-failed"}

        def __enter__(self):
            return self

        def __exit__(self, *_exception):
            pass

    def open_failed(_request, *, timeout):
        assert timeout == 3
        return FailedResponse()

    monkeypatch.setattr("clive.providers.http.urlopen", open_failed)

    def fail_stream():
        message = "stream failed"
        raise RuntimeError(message)

    with caplog.at_level(logging.INFO, logger="clive.providers.http"):
        with pytest.raises(RuntimeError, match="stream failed"):
            with external_http_response(
                Request("https://example.com/stream"), timeout=3
            ):
                fail_stream()

    message = caplog.messages[-1]
    assert "status=200" in message
    assert "request_id=request-failed" in message
    assert "error=RuntimeError" in message


def test_stream_captures_supported_provider_limit_headers(monkeypatch):
    client = PersistentJsonStreamClient(
        "http://localhost/stream",
        request_encoding="identity",
        retry_delays_seconds=(0,),
    )
    response = Response({
        "X-RateLimit-Limit-Tokens": "1000",
        "X-RateLimit-Remaining-Tokens": "250",
        "X-Codex-Primary-Used-Percent": "75",
        "Content-Type": "text/event-stream",
    })
    monkeypatch.setattr(client, "_open_once", _scripted_open([response], []))

    with client.open(payload={}, headers={}, timeout=1, cancel=Cancellation()):
        pass

    assert client.provider_limits == {
        "x-ratelimit-limit-tokens": "1000",
        "x-ratelimit-remaining-tokens": "250",
        "x-codex-primary-used-percent": "75",
    }


def test_stream_captures_limits_from_failed_response(monkeypatch):
    client = PersistentJsonStreamClient(
        "http://localhost/stream",
        request_encoding="identity",
        retry_delays_seconds=(0,),
    )
    error = HttpError(
        429, "usage limit reached", {"X-Codex-Primary-Used-Percent": "100"}
    )
    monkeypatch.setattr(client, "_open_once", _scripted_open([error], []))
    cancel = Cancellation()
    monkeypatch.setattr(cancel, "wait", lambda _delay: True)

    with pytest.raises(RequestCancelled):
        with client.open(payload={}, headers={}, timeout=1, cancel=cancel):
            pass

    assert client.provider_limits == {"x-codex-primary-used-percent": "100"}


def test_stream_open_exhausts_retry_schedule(monkeypatch):
    last_failure = HttpError(503, "still unavailable")
    outcomes = [
        HttpError(503, "unavailable"),
        ConnectionResetError(),
        RemoteDisconnected("peer disconnected"),
        last_failure,
        object(),
    ]
    attempts = []
    delays = []
    client = PersistentJsonStreamClient(
        "http://localhost/stream",
        request_encoding="identity",
        retry_delays_seconds=(0, 1, 5),
    )
    cancel = Cancellation()
    monkeypatch.setattr(
        client, "_open_once", _scripted_open(outcomes, attempts)
    )
    monkeypatch.setattr(
        cancel, "wait", lambda delay: delays.append(delay) or False
    )

    with pytest.raises(HttpError) as raised:
        with client.open(payload={}, headers={}, timeout=10, cancel=cancel):
            pytest.fail("retry schedule should have been exhausted")

    assert raised.value is last_failure
    assert len(attempts) == 4
    assert delays == [0, 1, 5]


@pytest.mark.parametrize(
    "error",
    [
        HttpError(400, "bad request"),
        HttpError(501, "not implemented"),
        BadStatusLine("unexpected protocol"),
        ssl.SSLCertVerificationError("certificate rejected"),
        URLError(ssl.SSLCertVerificationError("certificate rejected")),
        socket.gaierror(socket.EAI_NONAME, "unknown host"),
        URLError(socket.gaierror(socket.EAI_NONAME, "unknown host")),
    ],
)
def test_stream_open_does_not_retry_permanent_failure(monkeypatch, error):
    attempts = []
    client = PersistentJsonStreamClient(
        "http://localhost/stream",
        request_encoding="identity",
        retry_delays_seconds=(0, 1, 5),
    )
    monkeypatch.setattr(client, "_open_once", _scripted_open([error], attempts))

    with pytest.raises(type(error)) as raised:
        with client.open(
            payload={}, headers={}, timeout=1, cancel=Cancellation()
        ):
            pass

    assert raised.value is error
    assert len(attempts) == 1


def test_stream_open_does_not_schedule_retry_past_startup_budget(monkeypatch):
    failure = HttpError(503, "unavailable")
    clock = iter((10, 12))
    monkeypatch.setattr("clive.providers.http.monotonic", clock.__next__)
    attempts = []
    client = PersistentJsonStreamClient(
        "http://localhost/stream",
        request_encoding="identity",
        retry_delays_seconds=(2,),
    )
    monkeypatch.setattr(
        client, "_open_once", _scripted_open([failure], attempts)
    )
    cancel = Cancellation()

    def unexpected_wait(_delay):
        pytest.fail("retry delay exceeds remaining startup budget")

    monkeypatch.setattr(cancel, "wait", unexpected_wait)
    with pytest.raises(HttpError) as raised:
        with client.open(payload={}, headers={}, timeout=3, cancel=cancel):
            pytest.fail("startup budget should have been exhausted")

    assert raised.value is failure
    assert len(attempts) == 1


def test_stream_open_cancellation_interrupts_retry_delay(monkeypatch):
    attempts = []
    client = PersistentJsonStreamClient(
        "http://localhost/stream",
        request_encoding="identity",
        retry_delays_seconds=(1, 5),
    )
    cancel = Cancellation()
    monkeypatch.setattr(
        client,
        "_open_once",
        _scripted_open([HttpError(503, "unavailable")], attempts),
    )
    monkeypatch.setattr(cancel, "wait", lambda _delay: True)

    with pytest.raises(RequestCancelled):
        with client.open(payload={}, headers={}, timeout=10, cancel=cancel):
            pass

    assert len(attempts) == 1


def test_stream_failure_after_open_is_not_retried(monkeypatch):
    attempts = []
    client = PersistentJsonStreamClient(
        "http://localhost/stream",
        request_encoding="identity",
        retry_delays_seconds=(0, 1, 5),
    )
    monkeypatch.setattr(
        client, "_open_once", _scripted_open([object()], attempts)
    )

    def consume_open_stream():
        with client.open(
            payload={}, headers={}, timeout=1, cancel=Cancellation()
        ):
            message = "stream failed"
            raise OSError(message)

    with pytest.raises(OSError, match="stream failed"):
        consume_open_stream()

    assert len(attempts) == 1
