import json
import logging
import socket
import threading
from compression import zstd
from contextlib import contextmanager
from contextlib import suppress
from http.client import HTTPConnection
from http.client import HTTPSConnection
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener
from urllib.request import HTTPHandler
from urllib.request import HTTPSHandler
from urllib.request import Request
from urllib.request import urlopen

from clive.constants import LOOPBACK_HOSTS


class HttpError(RuntimeError):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


class RequestCancelled(Exception):
    """A request was abandoned by the caller rather than by the server."""


class Cancellation:
    """Lets another thread abandon a request that is blocked on a read.

    A reader waiting for a slow first token is inside a blocking socket
    read, so it cannot notice a flag. Closing the response from the
    cancelling thread makes that read fail immediately instead.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._socket = None
        self._response = None
        self._cancelled = False

    @property
    def is_cancelled(self):
        with self._lock:
            return self._cancelled

    def cancel(self):
        logging.getLogger(__name__).info("HTTP cancellation requested")
        with self._lock:
            self._cancelled = True
            peer = self._socket
            response = self._response
        _shutdown(peer)
        _close(response)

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
            self._response = response
            cancelled = self._cancelled
        if cancelled:
            _close(response)

    def detach(self):
        with self._lock:
            self._socket = None
            self._response = None

    def reset(self):
        """Ready the token for the next request, once none is running."""
        with self._lock:
            self._socket = None
            self._response = None
            self._cancelled = False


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
        def https_open(self, req):
            # Reuse the handler's own verified TLS context rather than
            # letting the connection build a fresh one.
            context = getattr(self, "_context", None)
            return self.do_open(
                connecting(HTTPSConnection), req, context=context
            )

    return build_opener(PlainHandler, SecureHandler)


def get_json(url, *, timeout, headers=None):
    logger = logging.getLogger(__name__)
    logger.debug("HTTP GET starting url=%s timeout=%s", url, timeout)
    _validate_http_url(url)
    request = Request(  # noqa: S310 -- URL validated above.
        url, headers=headers or {}, method="GET"
    )
    try:
        with urlopen(  # noqa: S310 -- URL validated above.
            request, timeout=timeout
        ) as response:
            value = json.load(response)
    except HTTPError as error:
        error_body = _read_error_body(error)
        logger.exception("HTTP GET failed url=%s status=%d", url, error.code)
        raise HttpError(error.code, error_body) from error
    if not isinstance(value, dict):
        message = "expected JSON object"
        raise TypeError(message)
    logger.debug("HTTP GET completed url=%s", url)
    return value


def request_json(url, *, body, headers, timeout):
    logger = logging.getLogger(__name__)
    logger.debug(
        "HTTP POST starting url=%s bytes=%d timeout=%s", url, len(body), timeout
    )
    _validate_http_url(url)
    request_headers = {"Accept-Encoding": "zstd", **headers}
    request = Request(  # noqa: S310 -- URL validated above.
        url, data=body, headers=request_headers, method="POST"
    )
    try:
        with urlopen(  # noqa: S310 -- URL validated above.
            request, timeout=timeout
        ) as response:
            with _decoded_response(response) as decoded_response:
                value = json.load(decoded_response)
    except HTTPError as error:
        error_body = _read_error_body(error)
        logger.exception("HTTP POST failed url=%s status=%d", url, error.code)
        raise HttpError(error.code, error_body) from error

    if not isinstance(value, dict):
        message = "expected JSON object"
        raise TypeError(message)
    logger.debug("HTTP POST completed url=%s", url)
    return value


@contextmanager
def open_json_stream(
    url, *, payload, headers, timeout, cancel, request_encoding="zstd"
):
    logger = logging.getLogger(__name__)
    json_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if request_encoding == "zstd":
        body = zstd.compress(json_body, level=4)
    elif request_encoding == "identity":
        body = json_body
    else:
        message = f"unsupported request content encoding {request_encoding!r}"
        raise ValueError(message)
    request_headers = {
        "Accept-Encoding": request_encoding,
        "Content-Encoding": request_encoding,
        "Content-Type": "application/json",
        **headers,
    }
    logger.info(
        "HTTP stream opening url=%s encoding=%s json_bytes=%d "
        "request_bytes=%d timeout=%s",
        url,
        request_encoding,
        len(json_body),
        len(body),
        timeout,
    )
    _validate_http_url(url)
    request = Request(  # noqa: S310 -- URL validated above.
        url, data=body, headers=request_headers, method="POST"
    )
    if cancel is not None and cancel.is_cancelled:
        raise RequestCancelled
    opener = None if cancel is None else _cancellable_opener(cancel)
    try:
        if opener is None:
            response = urlopen(  # noqa: S310 -- URL validated above.
                request, timeout=timeout
            )
        else:
            response = opener.open(request, timeout=timeout)
    except HTTPError as error:
        error_body = _read_error_body(error)
        logger.exception(
            "HTTP stream rejected url=%s status=%d", url, error.code
        )
        raise HttpError(error.code, error_body) from error
    except Exception as error:
        # Abandoning during the connection or the wait for headers tears
        # this open the same way it tears open a read.
        if cancel is not None and cancel.is_cancelled:
            raise RequestCancelled from error
        raise
    if cancel is not None:
        cancel.attach(response)
    logger.info(
        "HTTP stream connected url=%s status=%s response_encoding=%s",
        url,
        getattr(response, "status", None),
        response.headers.get("Content-Encoding", "identity"),
    )
    try:
        with _decoded_response(response) as decoded_response:
            yield decoded_response
    except Exception as error:
        # Tearing the socket out from under a blocked reader can surface
        # as almost anything, so once cancelled every failure here is
        # the cancellation landing rather than a fault worth reporting.
        if cancel is not None and cancel.is_cancelled:
            raise RequestCancelled from error
        raise
    finally:
        if cancel is not None:
            cancel.detach()
        with suppress(OSError, ValueError):
            response.close()
        logger.debug("HTTP stream closed url=%s", url)
    # Shutting the socket down can also end the body cleanly rather than
    # raising, which would otherwise read as a truncated response.
    if cancel is not None and cancel.is_cancelled:
        raise RequestCancelled


@contextmanager
def _decoded_response(response):
    content_encoding = response.headers.get("Content-Encoding", "identity")
    if content_encoding == "identity":
        yield response
        return
    if content_encoding == "zstd":
        with zstd.ZstdFile(response) as decoded_response:
            yield decoded_response
        return
    message = f"unsupported response content encoding {content_encoding!r}"
    raise ValueError(message)


def _read_error_body(error):
    with error:
        with _decoded_response(error) as decoded_response:
            return decoded_response.read().decode("utf-8", errors="replace")


def iter_server_sent_events(lines):
    data_lines = []
    for raw_line in lines:
        line = raw_line.decode("utf-8").rstrip("\r\n")
        if not line:
            if data_lines:
                event = _parse_event(data_lines)
                data_lines.clear()
                if event is None:
                    return
                yield event
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))

    if data_lines:
        event = _parse_event(data_lines)
        if event is not None:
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
