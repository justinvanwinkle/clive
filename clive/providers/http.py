import json
from compression import zstd
from contextlib import contextmanager
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request
from urllib.request import urlopen


class HttpError(RuntimeError):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


def get_json(url, *, headers=None, timeout=30):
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
        raise HttpError(error.code, error_body) from error
    if not isinstance(value, dict):
        message = "expected JSON object"
        raise TypeError(message)
    return value


def request_json(url, *, body, headers, timeout=30):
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
        raise HttpError(error.code, error_body) from error

    if not isinstance(value, dict):
        message = "expected JSON object"
        raise TypeError(message)
    return value


@contextmanager
def open_json_stream(
    url, *, payload, headers, request_encoding="zstd", timeout=300
):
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
    _validate_http_url(url)
    request = Request(  # noqa: S310 -- URL validated above.
        url, data=body, headers=request_headers, method="POST"
    )
    try:
        response = urlopen(  # noqa: S310 -- URL validated above.
            request, timeout=timeout
        )
    except HTTPError as error:
        error_body = _read_error_body(error)
        raise HttpError(error.code, error_body) from error
    try:
        with _decoded_response(response) as decoded_response:
            yield decoded_response
    finally:
        response.close()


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
    is_local_test_url = parsed.scheme == "http" and parsed.hostname in {
        "127.0.0.1",
        "::1",
        "localhost",
    }
    if parsed.scheme == "https" or is_local_test_url:
        return
    message = "HTTP URL must use HTTPS or loopback HTTP"
    raise ValueError(message)
