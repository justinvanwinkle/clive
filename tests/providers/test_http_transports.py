import json
import logging
import queue
import threading
from compression import zstd
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextlib import suppress
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit

import pytest

from clive.providers.http import Cancellation
from clive.providers.http import HttpError
from clive.providers.http import PersistentJsonStreamClient
from clive.providers.http import request_json
from clive.providers.http import RequestCancelled
from tests.providers.http_support import running_server


@pytest.fixture(autouse=True)
def isolated_proxy_environment(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NO_PROXY", "*")


@contextmanager
def serving_reply(body, *, status=200, encoding="identity", pause=False):
    recorded = queue.Queue()
    entered = threading.Event()
    release = threading.Event()
    wire_body = zstd.compress(body) if encoding == "zstd" else body

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            content = self.rfile.read(int(self.headers["Content-Length"]))
            recorded.put((self.path, content, self.headers))
            self.send_response(status)
            self.send_header("Content-Length", str(len(wire_body)))
            self.send_header("Content-Encoding", encoding)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Request-Id", "request-17")
            self.send_header("X-RateLimit-Remaining-Tokens", "17")
            self.send_header("X-Repeated", "one")
            self.send_header("X-Repeated", "two")
            self.end_headers()
            self.wfile.flush()
            entered.set()
            if pause:
                release.wait(timeout=5)
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(wire_body)

        def log_message(self, format, *args):
            pass

    with running_server(Handler, timeout=2) as url:
        try:
            yield f"{url}/stream", recorded, entered, release
        finally:
            release.set()


@contextmanager
def stream(
    route,
    url,
    *,
    timeout,
    payload=None,
    headers=None,
    encoding="identity",
    cancel,
):
    arguments = {
        "payload": {} if payload is None else payload,
        "headers": {} if headers is None else headers,
        "timeout": timeout,
        "cancel": cancel,
    }
    with pytest.MonkeyPatch.context() as patch:
        if route == "urllib":
            patch.setattr(
                "clive.providers.http.proxy_bypass", lambda _host: False
            )
            patch.setattr(
                "clive.providers.http.getproxies", lambda: {"http": "unused"}
            )
        client = PersistentJsonStreamClient(
            url, request_encoding=encoding, retry_delays_seconds=(0,)
        )
    try:
        with client.open(**arguments) as response:
            yield response
    finally:
        client.close()


@pytest.mark.parametrize("encoding", ["identity", "zstd"])
@pytest.mark.parametrize(
    "body", [b"", "snowman: \u2603".encode(), b"bad\xffbody", b"line\n\x1b[31m"]
)
@pytest.mark.parametrize("route", ["direct", "urllib", "json"])
def test_http_error_status_body_and_headers_match_all_paths(
    encoding, body, route, caplog
):
    with serving_reply(body, status=400, encoding=encoding) as (url, _, _, _):
        if route == "json":
            with pytest.raises(HttpError) as caught:
                request_json(url, body=b"x=1", headers={}, timeout=1)
            error = caught.value
        else:
            error = consume(route, url, Cancellation(), 1)
            assert isinstance(error, HttpError)
        assert error.status == 400
        assert error.body == body.decode("utf-8", errors="replace")
        assert error.headers is not None
        assert error.headers.get("x-request-id") == "request-17"
        assert error.headers.get_all("X-Repeated") == ["one", "two"]
        assert error.headers.get("x-ratelimit-remaining-tokens") == "17"
    assert (
        caplog.messages.count(
            "HTTP error response status=400 request_id=request-17 "
            f"body={error.body!r}"
        )
        == 1
    )


@pytest.mark.parametrize("encoding", ["identity", "zstd"])
@pytest.mark.parametrize("custom", [False, True])
def test_stream_requests_have_identical_encoding_and_header_overrides(
    encoding, custom
):
    payload = {"items": [1, None], "label": "snowman: \u2603"}
    headers = {"X-Client": "test"}
    if custom:
        headers.update({
            "content-type": "application/custom+json",
            "accept-encoding": "identity",
        })
    original = dict(headers)
    with serving_reply(b"complete", encoding=encoding) as (url, requests, _, _):
        for route in ("direct", "urllib"):
            with stream(
                route,
                url,
                cancel=Cancellation(),
                payload=payload,
                headers=headers,
                encoding=encoding,
                timeout=1,
            ) as response:
                assert response.read() == b"complete"
        direct = requests.get(timeout=1)
        urllib = requests.get(timeout=1)
    assert direct[:2] == urllib[:2]
    data = zstd.decompress(direct[1]) if encoding == "zstd" else direct[1]
    assert json.loads(data) == payload
    for received in (direct[2], urllib[2]):
        assert received.get_all("Content-Type") == [
            "application/custom+json" if custom else "application/json"
        ]
        assert received.get_all("Accept-Encoding") == [
            "identity" if custom else encoding
        ]
        expected_encoding = "zstd" if encoding == "zstd" else None
        assert received.get("Content-Encoding") == expected_encoding
        assert received.get("X-Client") == "test"
    assert headers == original


@pytest.mark.parametrize("encoding", ["identity", "zstd"])
def test_request_json_preserves_preencoded_form_body(encoding):
    with serving_reply(b'{"ok": true}', encoding=encoding) as (
        url,
        requests,
        _,
        _,
    ):
        assert request_json(
            url,
            body=b"grant_type=test&value=a%2Bb",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=1,
        ) == {"ok": True}
        _, body, headers = requests.get(timeout=1)
        assert body == b"grant_type=test&value=a%2Bb"
        assert headers["Content-Type"] == "application/x-www-form-urlencoded"


@contextmanager
def forwarding_proxy(origin):
    target = urlsplit(origin)
    recorded = queue.Queue()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            parsed = urlsplit(self.path)
            if (parsed.hostname, parsed.port) != (target.hostname, target.port):
                self.send_error(400)
                return
            body = self.rfile.read(int(self.headers["Content-Length"]))
            recorded.put(self.path)
            connection = HTTPConnection(target.hostname, target.port, timeout=2)
            try:
                connection.request(
                    "POST",
                    parsed.path,
                    body=body,
                    headers=dict(self.headers.items()),
                )
                response = connection.getresponse()
                self.send_response_only(response.status)
                for name, value in response.getheaders():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(response.read())
            finally:
                connection.close()

        def log_message(self, format, *args):
            pass

    with running_server(Handler, timeout=2) as url:
        yield url, recorded


@pytest.mark.parametrize("status", [200, 400])
@pytest.mark.parametrize("encoding", ["identity", "zstd"])
@pytest.mark.parametrize("request_encoding", ["identity", "zstd"])
def test_proxy_routing_preserves_response_limit_metadata(
    monkeypatch, status, encoding, request_encoding
):
    with serving_reply(b"body", status=status, encoding=encoding) as (
        url,
        _,
        _,
        _,
    ):
        with forwarding_proxy(url) as (proxy, requests):
            monkeypatch.setenv("http_proxy", proxy)
            monkeypatch.setenv("no_proxy", "")
            monkeypatch.setenv("NO_PROXY", "")
            client = PersistentJsonStreamClient(
                url,
                request_encoding=request_encoding,
                retry_delays_seconds=(0,),
            )
            try:
                if status == 400:
                    with pytest.raises(HttpError):
                        with client.open(
                            payload={},
                            headers={},
                            timeout=1,
                            cancel=Cancellation(),
                        ):
                            pass
                else:
                    with client.open(
                        payload={}, headers={}, timeout=1, cancel=Cancellation()
                    ) as response:
                        assert response.read() == b"body"
                assert requests.get(timeout=1) == url
                assert client.provider_limits == {
                    "x-ratelimit-remaining-tokens": "17"
                }
            finally:
                client.close()


def test_closed_proxy_client_rejects_request_without_io(monkeypatch):
    with serving_reply(b"body") as (url, _, _, _):
        with forwarding_proxy(url) as (proxy, requests):
            monkeypatch.setenv("http_proxy", proxy)
            monkeypatch.setenv("no_proxy", "")
            monkeypatch.setenv("NO_PROXY", "")
            client = PersistentJsonStreamClient(
                url, request_encoding="identity", retry_delays_seconds=()
            )
            client.close()
            with pytest.raises(RuntimeError, match="client is closed"):
                with client.open(
                    payload={}, headers={}, timeout=1, cancel=Cancellation()
                ):
                    pytest.fail("Closed transport admitted a request")
            assert requests.empty()


def consume(route, url, cancel, timeout):
    try:
        with stream(route, url, cancel=cancel, timeout=timeout) as response:
            return response.read()
    except Exception as error:
        return error


@pytest.mark.parametrize("route", ["direct", "proxy"])
@pytest.mark.parametrize("encoding", ["identity", "zstd"])
def test_server_error_body_is_logged_before_retry(
    route, encoding, monkeypatch, caplog
):
    class CancelOnRetry(Cancellation):
        def wait(self, timeout):
            self.cancel()
            return super().wait(timeout)

    body = b'{"error":{"message":"context too long","code":"server_error"}}'
    with serving_reply(body, status=500, encoding=encoding) as (url, _, _, _):
        with forwarding_proxy(url) as (proxy, _):
            if route == "proxy":
                monkeypatch.setenv("http_proxy", proxy)
                monkeypatch.setenv("no_proxy", "")
                monkeypatch.setenv("NO_PROXY", "")
            with pytest.raises(RequestCancelled):
                with stream("direct", url, timeout=1, cancel=CancelOnRetry()):
                    pytest.fail("HTTP 500 must not yield a response")

    body_message = (
        "HTTP error response status=500 request_id=request-17 "
        'body=\'{"error":{"message":"context too long",'
        '"code":"server_error"}}\''
    )
    assert caplog.messages.count(body_message) == 1
    retry_index = next(
        i
        for i, message in enumerate(caplog.messages)
        if message.startswith("HTTP stream open failed; retrying")
    )
    assert caplog.messages.index(body_message) < retry_index


@pytest.mark.parametrize("route", ["direct", "urllib"])
def test_stream_timeout_and_cancellation_remain_distinct(route):
    with serving_reply(b"unfinished", pause=True) as (url, _, _, release):
        with ThreadPoolExecutor(max_workers=1) as requests:
            future = requests.submit(consume, route, url, Cancellation(), 0.2)
            try:
                assert isinstance(future.result(timeout=3), TimeoutError)
            finally:
                release.set()
    with serving_reply(b"unfinished", pause=True) as (url, _, entered, release):
        cancel = Cancellation()
        with ThreadPoolExecutor(max_workers=1) as requests:
            future = requests.submit(consume, route, url, cancel, 2)
            try:
                assert entered.wait(timeout=2)
                cancel.cancel()
                assert isinstance(future.result(timeout=1), RequestCancelled)
            finally:
                release.set()


@pytest.mark.parametrize("route", ["direct", "urllib"])
def test_cancelled_stream_sends_no_request_and_token_can_be_reset(route):
    with serving_reply(b"complete") as (url, requests, _, _):
        cancel = Cancellation()
        cancel.cancel()
        with pytest.raises(RequestCancelled):
            with stream(route, url, timeout=1, cancel=cancel) as response:
                response.read()
        assert requests.empty()
        cancel.reset()
        with stream(route, url, timeout=1, cancel=cancel) as response:
            assert response.read() == b"complete"
        assert requests.get(timeout=1)[0] == "/stream"
        assert requests.empty()


@pytest.mark.parametrize("route", ["direct", "urllib"])
def test_unsupported_request_encoding_sends_no_request(route):
    with serving_reply(b"complete") as (url, requests, _, _):
        with pytest.raises(ValueError, match="unsupported request"):
            with stream(
                route, url, cancel=Cancellation(), timeout=1, encoding="gzip"
            ) as response:
                response.read()
        assert requests.empty()


@pytest.mark.parametrize("route", ["direct", "urllib"])
def test_unsupported_response_encoding_is_rejected(route):
    with serving_reply(b"unsupported", encoding="gzip") as (url, _, _, _):
        with pytest.raises(ValueError, match="unsupported response"):
            with stream(
                route, url, cancel=Cancellation(), timeout=1
            ) as response:
                response.read()


@pytest.mark.parametrize("route", ["direct", "urllib"])
@pytest.mark.parametrize("outcome", ["success", "rejected", "consume-failed"])
def test_transport_logs_share_metadata_without_secrets(route, outcome, caplog):
    status = 400 if outcome == "rejected" else 200
    with serving_reply(b"complete", status=status) as (url, _, _, _):
        request_url = f"{url}?token=secret"
        with caplog.at_level(logging.INFO, logger="clive.providers.http"):
            if outcome == "success":
                with stream(
                    route, request_url, cancel=Cancellation(), timeout=1
                ) as response:
                    assert response.read() == b"complete"
            else:
                error_type = HttpError if outcome == "rejected" else ValueError
                message = "consumer rejected the data"
                with pytest.raises(error_type):
                    with stream(
                        route, request_url, cancel=Cancellation(), timeout=1
                    ):
                        raise ValueError(message)
    messages = [
        message
        for message in caplog.messages
        if message.startswith("external HTTP call")
    ]
    assert len(messages) == 2
    assert messages[0] == (
        f"external HTTP call starting method=POST url={url} timeout=1"
    )
    result = messages[1]
    expected = "completed" if outcome == "success" else "failed"
    assert result.startswith(
        f"external HTTP call {expected} method=POST url={url} "
        f"status={status} request_id=request-17 "
    )
    if outcome == "consume-failed":
        assert "error=ValueError " in result
    elif outcome == "rejected":
        error = "HTTPError" if route == "urllib" else "HttpError"
        assert f"error={error} " in result
    assert "elapsed_ms=" in result
    assert "secret" not in "\n".join(messages)
