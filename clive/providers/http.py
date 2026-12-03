import errno
import json
import logging
import math
import select
import socket
import threading
import time
from compression import zstd
from contextlib import contextmanager
from contextlib import ExitStack
from contextlib import suppress
from http.client import HTTPConnection
from http.client import HTTPSConnection
from time import monotonic
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import build_opener
from urllib.request import getproxies
from urllib.request import HTTPHandler
from urllib.request import HTTPSHandler
from urllib.request import proxy_bypass
from urllib.request import Request
from urllib.request import urlopen

from clive.constants import LOOPBACK_HOSTS
from clive.constants import PROVIDER_LIMIT_HEADER_PREFIXES
from clive.worker_thread import WorkScope

log = logging.getLogger(__name__)


class HttpError(RuntimeError):
    def __init__(self, status, body, headers=None):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body
        self.headers = headers


class RequestCancelled(Exception):
    """A request was abandoned by the caller rather than by the server."""


class ProviderLimits:
    def __init__(self):
        self._lock = threading.Lock()
        self._headers = {}

    def capture(self, headers):
        if headers is None:
            return
        try:
            items = headers.items()
        except AttributeError:
            return
        captured = {
            str(name).lower(): str(value)
            for name, value in items
            if str(name).lower().startswith(PROVIDER_LIMIT_HEADER_PREFIXES)
        }
        if not captured:
            return
        with self._lock:
            self._headers.update(captured)

    def snapshot(self):
        with self._lock:
            return dict(self._headers)


class Cancellation:
    """Lets another thread abandon a request that is blocked on a read.

    A reader waiting for a slow first token is inside a blocking socket
    read, so it cannot notice a flag. Shutting down the socket from the
    cancelling thread makes that read fail immediately instead.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._cancelled_event = threading.Event()
        self._socket = None
        self._cancelled = False
        self._requests = WorkScope(lambda resource: resource.interrupt())

    @property
    def is_cancelled(self):
        with self._lock:
            return self._cancelled

    def cancel(self):
        log.info("HTTP cancellation requested")
        with self._lock:
            self._cancelled = True
            self._cancelled_event.set()
            peer = self._socket
            requests = self._requests
        requests.cancel()
        _shutdown(peer)

    def blocking_on(self, resource):
        with self._lock:
            requests = self._requests
        return requests.blocking_on(resource)

    def interrupt(self):
        self.cancel()

    def attach_socket(self, peer):
        """Take the socket as soon as it exists, before any reply.

        Most of the wait is spent before response headers arrive, so a
        token that only learns the socket afterwards cannot abandon the
        request during exactly the wait the user is reacting to.
        """
        with self._lock:
            self._socket = peer
            cancelled = self._cancelled
        if cancelled:
            _shutdown(peer)

    def attach(self, response):
        with self._lock:
            cancelled = self._cancelled
        if cancelled:
            _close(response)

    def detach(self):
        with self._lock:
            self._socket = None

    def reset(self):
        """Ready the token for the next request, once none is running."""
        with self._lock:
            self._socket = None
            self._cancelled = False
            self._cancelled_event.clear()
            self._requests = WorkScope(lambda resource: resource.interrupt())

    def wait(self, timeout):
        """Wait until cancellation or the retry delay expires."""
        return self._cancelled_event.wait(timeout)


def _encoded_json_request(
    payload, headers, request_encoding, *, compression_level=None
):
    json_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    defaults = {"Content-Type": "application/json"}
    if request_encoding == "zstd":
        compression = (
            {} if compression_level is None else {"level": compression_level}
        )
        body = zstd.compress(json_body, **compression)
        defaults["Content-Encoding"] = "zstd"
        defaults["Accept-Encoding"] = "zstd"
    elif request_encoding == "identity":
        body = json_body
    else:
        message = f"unsupported request content encoding {request_encoding!r}"
        raise ValueError(message)
    request_headers = _merged_headers(defaults, headers)
    log.debug(
        "HTTP stream encoding=%s json_bytes=%d request_bytes=%d",
        request_encoding,
        len(json_body),
        len(body),
    )
    return body, request_headers


def _merged_headers(defaults, headers):
    merged = {}
    for name, value in (*defaults.items(), *headers.items()):
        merged[name.lower()] = (name, value)
    return dict(merged.values())


def _response_error(response):
    with _decoded_response(response) as decoded_response:
        body = decoded_response.read().decode("utf-8", errors="replace")
    log.warning(
        "HTTP error response status=%s request_id=%s body=%r",
        response.status,
        _response_request_id(response),
        body,
    )
    return HttpError(response.status, body, response.headers)


@contextmanager
def external_http_response(request, *, timeout, opener=None):
    method = request.get_method() if isinstance(request, Request) else "GET"
    url = request.full_url if isinstance(request, Request) else request
    request_log = HttpCallLog(method, url, timeout)
    response = None
    try:
        open_request = urlopen if opener is None else opener
        with open_request(request, timeout=timeout) as response:
            yield response
            status = _status(response)
            request_id = _response_request_id(response)
    except Exception as error:
        error_status = error.code if isinstance(error, HTTPError) else None
        request_log.failed(response, error, error_status=error_status)
        raise
    request_log.completed(status, request_id)


@contextmanager
def interruptible_http(cancel, *, opener):
    # Register a request-local socket without taking over the caller's token.
    request = Cancellation()
    with cancel.blocking_on(request):
        try:
            if request.is_cancelled:
                raise RequestCancelled
            yield (
                _cancellable_opener(request).open if opener is None else opener
            )
        except RequestCancelled:
            raise
        except Exception as error:
            if request.is_cancelled:
                raise RequestCancelled from error
            raise
        finally:
            request.detach()
        if request.is_cancelled:
            raise RequestCancelled


class HttpCallLog:
    def __init__(self, method, url, timeout):
        self._method = method
        self._url = _http_log_url(url)
        self._started = time.monotonic()
        log.info(
            "external HTTP call starting method=%s url=%s timeout=%s",
            method,
            self._url,
            timeout,
        )

    def completed(self, status, request_id):
        log.info(
            "external HTTP call completed method=%s url=%s status=%s "
            "request_id=%s elapsed_ms=%d",
            self._method,
            self._url,
            status,
            request_id,
            int((time.monotonic() - self._started) * 1000),
        )

    def failed(self, response, error, *, error_status):
        status = error_status if response is None else _status(response)
        log.warning(
            "external HTTP call failed method=%s url=%s status=%s "
            "request_id=%s error=%s elapsed_ms=%d",
            self._method,
            self._url,
            status,
            _response_request_id(response or error),
            type(error).__name__,
            int((time.monotonic() - self._started) * 1000),
        )


class StreamingClient:
    """Shared connection, headers, and timeout for a provider stream API."""

    def __init__(
        self,
        endpoint,
        headers,
        *,
        retry_delays_seconds,
        timeout_seconds,
        request_encoding="identity",
        transport_options,
        recorder=None,
    ):
        self._timeout_seconds = timeout_seconds
        self._headers = dict(headers)
        compression_level = transport_options["http_compression_level"]
        accept_compression = transport_options["http_compression"]
        if not accept_compression:
            request_encoding = "identity"
        self._http = PersistentJsonStreamClient(
            endpoint,
            request_encoding=request_encoding,
            compression_level=compression_level,
            accept_compression=accept_compression,
            retry_delays_seconds=retry_delays_seconds,
            recorder=recorder,
        )

    def close(self):
        self._http.close()

    @property
    def provider_limits(self):
        return self._http.provider_limits

    def __enter__(self):
        return self

    def __exit__(self, error_type, error, traceback):
        self.close()


def _status(response):
    try:
        return response.status
    except AttributeError:
        return None


@contextmanager
def _urllib_response(request, *, timeout, opener=None):
    try:
        with external_http_response(
            request, timeout=timeout, opener=opener
        ) as response:
            yield response
    except HTTPError as error:
        with error:
            raise _response_error(error) from error


def _http_log_url(url):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    authority = host
    if parsed.port is not None:
        authority = f"{authority}:{parsed.port}"
    return f"{parsed.scheme}://{authority}{parsed.path or '/'}"


def _response_request_id(response):
    if response is None:
        return None
    try:
        headers = response.headers
    except AttributeError:
        return None
    if headers is None:
        return None
    try:
        items = headers.items()
    except AttributeError:
        return None
    request_ids = {str(name).lower(): value for name, value in items}
    for name in ("x-request-id", "request-id", "openai-request-id"):
        if value := request_ids.get(name):
            return value
    return None


class PersistentJsonStreamClient:
    """Own reusable direct HTTP connections for one fixed endpoint."""

    def __init__(
        self,
        url,
        *,
        request_encoding,
        retry_delays_seconds,
        recorder=None,
        compression_level=None,
        accept_compression=True,
    ):
        _validate_http_url(url)
        retry_delays_seconds = tuple(retry_delays_seconds)
        if any(
            not math.isfinite(delay) or delay < 0
            for delay in retry_delays_seconds
        ):
            message = "HTTP retry delays must be finite and nonnegative"
            raise ValueError(message)
        parsed = urlsplit(url)
        self._url = url
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port
        self._target = parsed.path or "/"
        if parsed.query:
            self._target = f"{self._target}?{parsed.query}"
        self._request_encoding = request_encoding
        self._compression_level = compression_level
        self._accept_compression = accept_compression
        self._retry_delays_seconds = retry_delays_seconds
        self._recorder = recorder
        self._provider_limits = ProviderLimits()
        self._lock = threading.Lock()
        self._idle = []
        self._closed = False
        proxies = getproxies()
        self._use_urllib = parsed.scheme in proxies and not proxy_bypass(
            parsed.hostname
        )

    def close(self):
        with self._lock:
            self._closed = True
            connections = self._idle
            self._idle = []
        for connection in connections:
            connection.close()

    @property
    def provider_limits(self):
        return self._provider_limits.snapshot()

    @contextmanager
    def open(self, *, payload, headers, timeout, cancel):
        if not self._accept_compression:
            headers = _merged_headers(headers, {"Accept-Encoding": "identity"})
        if self._recorder is not None:
            # Recorded once per call rather than per attempt: a retry
            # resends these exact bytes.
            self._recorder.record(
                transport=_http_log_url(self._url),
                payload=payload,
                headers=headers,
            )
        deadline = monotonic() + timeout
        retry_delays = iter(self._retry_delays_seconds)
        while True:
            if cancel.is_cancelled:
                raise RequestCancelled
            stream = self._open_once(
                payload=payload, headers=headers, timeout=timeout, cancel=cancel
            )
            with ExitStack() as stack:
                try:
                    response = stack.enter_context(stream)
                except HttpError as error:
                    self._provider_limits.capture(error.headers)
                    if error.status not in (408, 429, 500, 502, 503, 504, 529):
                        raise
                    failure = error
                except (TimeoutError, ConnectionError) as error:
                    failure = error
                except URLError as error:
                    code = getattr(error.reason, "errno", None)
                    if not _transient_errno(code):
                        raise
                    failure = error
                except OSError as error:
                    if not _transient_errno(error.errno):
                        raise
                    failure = error
                else:
                    try:
                        response_headers = response.headers
                    except AttributeError:
                        response_headers = None
                    self._provider_limits.capture(response_headers)
                    yield response
                    return
            if not _wait_to_retry(retry_delays, deadline, cancel, failure):
                raise failure

    @contextmanager
    def _open_once(self, *, payload, headers, timeout, cancel):
        body, request_headers = _encoded_json_request(
            payload,
            headers,
            self._request_encoding,
            compression_level=self._compression_level,
        )
        try:
            if cancel.is_cancelled:
                raise RequestCancelled
            if self._use_urllib:
                with self._lock:
                    if self._closed:
                        message = "Provider HTTP client is closed"
                        raise RuntimeError(message)
                raw = self._open_proxy(body, request_headers, timeout, cancel)
            else:
                raw = self._open_direct(body, request_headers, timeout, cancel)
            with raw as response:
                cancel.attach(response)
                if response.status >= 400:
                    raise _response_error(response)
                with _decoded_response(response) as decoded:
                    yield decoded
        except RequestCancelled:
            raise
        except Exception as error:
            if cancel.is_cancelled:
                raise RequestCancelled from error
            raise
        if cancel.is_cancelled:
            raise RequestCancelled

    @contextmanager
    def _open_proxy(self, body, headers, timeout, cancel):
        request = Request(self._url, data=body, headers=headers)
        opener = _cancellable_opener(cancel)
        try:
            with _urllib_response(
                request, timeout=timeout, opener=opener.open
            ) as response:
                yield response
        finally:
            cancel.detach()

    @contextmanager
    def _open_direct(self, body, headers, timeout, cancel):
        request_log = HttpCallLog("POST", self._url, timeout)
        connection = self._acquire(timeout)
        response = None
        reusable = False
        try:
            if cancel.is_cancelled:
                raise RequestCancelled
            if connection.sock is None:
                connection.connect()
            cancel.attach_socket(connection.sock)
            connection.request("POST", self._target, body=body, headers=headers)
            response = connection.getresponse()
            self._provider_limits.capture(response.headers)
            yield response
            response.read()
            reusable = not response.will_close
        except Exception as error:
            error_status = (
                error.status if isinstance(error, HttpError) else None
            )
            request_log.failed(response, error, error_status=error_status)
            raise
        finally:
            # Release only after removing the cancellation attachment.
            cancel.detach()
            if response is not None:
                _close(response)
            if reusable and connection.sock is not None:
                self._release(connection)
            else:
                connection.close()
        request_log.completed(_status(response), _response_request_id(response))

    def _acquire(self, timeout):
        while True:
            with self._lock:
                if self._closed:
                    message = "HTTP client is closed"
                    raise RuntimeError(message)
                connection = self._idle.pop() if self._idle else None
            if connection is None:
                break
            if _idle_connection_is_stale(connection):
                log.info("discarding remotely closed idle HTTP connection")
                connection.close()
                continue
            connection.timeout = timeout
            connection.sock.settimeout(timeout)
            return connection
        connection_type = (
            HTTPSConnection if self._scheme == "https" else HTTPConnection
        )
        return connection_type(self._host, self._port, timeout=timeout)

    def _release(self, connection):
        with self._lock:
            if not self._closed:
                self._idle.append(connection)
                return
        connection.close()


def _idle_connection_is_stale(connection):
    peer = connection.sock
    if peer is None:
        return True
    readable, _, exceptional = select.select((peer,), (), (peer,), 0)
    return bool(readable or exceptional)


def _transient_errno(code):
    return code in (
        errno.ECONNABORTED,
        errno.ECONNREFUSED,
        errno.ECONNRESET,
        errno.EHOSTUNREACH,
        errno.ENETDOWN,
        errno.ENETUNREACH,
        errno.EPIPE,
        errno.ETIMEDOUT,
        socket.EAI_AGAIN,
    )


def _wait_to_retry(delays, deadline, cancel, error):
    if cancel.is_cancelled:
        raise RequestCancelled from error
    delay = next(delays, None)
    if delay is None or delay >= deadline - monotonic():
        return False
    log.warning(
        "HTTP stream open failed; retrying delay_seconds=%s error=%s",
        delay,
        type(error).__name__,
    )
    if cancel.wait(delay):
        raise RequestCancelled from error
    return monotonic() < deadline


def _shutdown(peer):
    """Wake any thread blocked reading this socket.

    Closing the response alone leaves a reader parked inside recv, so
    the socket is broken open instead. This races that reader by design;
    it has already been told to stop, so a failure here changes nothing.
    """
    if peer is None:
        return
    with suppress(OSError, ValueError):
        peer.shutdown(socket.SHUT_RDWR)


def _close(response):
    if response is None:
        return
    with suppress(OSError, ValueError):
        response.close()


def _cancellable_opener(cancel):
    """An opener that hands cancel the socket the moment it connects.

    Built on urllib's own handlers so proxy and redirect handling stay
    exactly as they were; only the connection class changes.
    """

    def connecting(base):
        class Connection(base):
            def connect(self):
                super().connect()
                cancel.attach_socket(self.sock)

        return Connection

    class PlainHandler(HTTPHandler):
        def http_open(self, req):
            return self.do_open(connecting(HTTPConnection), req)

    class SecureHandler(HTTPSHandler):
        _context = None

        def https_open(self, req):
            # Reuse the handler's own verified TLS context rather than
            # letting the connection build a fresh one.
            return self.do_open(
                connecting(HTTPSConnection), req, context=self._context
            )

    return build_opener(PlainHandler, SecureHandler)


def request_json(url, *, body, headers, timeout):
    _validate_http_url(url)
    request_headers = _merged_headers({"Accept-Encoding": "zstd"}, headers)
    request = Request(url, data=body, headers=request_headers, method="POST")
    with _urllib_response(request, timeout=timeout) as response:
        with _decoded_response(response) as decoded_response:
            value = json.load(decoded_response)

    if not isinstance(value, dict):
        message = "expected JSON object"
        raise TypeError(message)
    return value


class ZstdHttpResponse(zstd.ZstdFile):
    def __init__(self, response):
        super().__init__(response)
        self.headers = response.headers
        self.status = response.status


@contextmanager
def _decoded_response(response):
    content_encoding = response.headers.get("Content-Encoding", "identity")
    if content_encoding == "identity":
        yield response
        return
    if content_encoding == "zstd":
        with ZstdHttpResponse(response) as decoded_response:
            yield decoded_response
        return
    message = f"unsupported response content encoding {content_encoding!r}"
    raise ValueError(message)


def iter_server_sent_events(lines, *, include_done=False):
    """Yield JSON events, optionally exposing [DONE] as None before stopping."""
    data_lines = []
    for raw_line in lines:
        line = raw_line.decode("utf-8").rstrip("\r\n")
        if not line:
            if data_lines:
                event = _parse_event(data_lines)
                data_lines.clear()
                if event is None:
                    if include_done:
                        yield None
                    return
                yield event
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))

    if data_lines:
        event = _parse_event(data_lines)
        if event is not None or include_done:
            yield event


def _parse_event(data_lines):
    data = "\n".join(data_lines)
    if data == "[DONE]":
        return None
    value = json.loads(data)
    if not isinstance(value, dict):
        message = "expected JSON object in event"
        raise TypeError(message)
    return value


def _validate_http_url(url):
    parsed = urlsplit(url)
    is_local_test_url = (
        parsed.scheme == "http" and parsed.hostname in LOOPBACK_HOSTS
    )
    if parsed.scheme == "https" or is_local_test_url:
        return
    message = "HTTP URL must use HTTPS or loopback HTTP"
    raise ValueError(message)
