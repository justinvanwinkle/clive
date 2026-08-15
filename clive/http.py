import json
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request
from urllib.request import urlopen


class HttpError(RuntimeError):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


def request_json(url, *, body, headers, timeout=30):
    _validate_http_url(url)
    request = Request(  # noqa: S310 -- URL validated above.
        url, data=body, headers=dict(headers), method="POST"
    )
    try:
        with urlopen(  # noqa: S310 -- URL validated above.
            request, timeout=timeout
        ) as response:
            value = json.load(response)
    except HTTPError as error:
        error_body = error.read().decode("utf-8", errors="replace")
        raise HttpError(error.code, error_body) from error

    if not isinstance(value, dict):
        message = "expected JSON object"
        raise TypeError(message)
    return value


def open_json_stream(url, *, payload, headers, timeout=300):
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request_headers = {"Content-Type": "application/json", **headers}
    _validate_http_url(url)
    request = Request(  # noqa: S310 -- URL validated above.
        url, data=body, headers=request_headers, method="POST"
    )
    try:
        return urlopen(request, timeout=timeout)  # noqa: S310 -- URL validated above.
    except HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")
        raise HttpError(error.code, body) from error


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
