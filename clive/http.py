import json
from collections.abc import Iterable, Iterator, Mapping
from typing import Any, BinaryIO
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class HttpError(RuntimeError):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


def request_json(
    url: str,
    *,
    body: bytes,
    headers: Mapping[str, str],
    timeout: float = 30,
) -> dict[str, Any]:
    request = Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urlopen(request, timeout=timeout) as response:
            value = json.load(response)
    except HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")
        raise HttpError(error.code, body) from error

    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object from {url}")
    return value


def open_json_stream(
    url: str,
    *,
    payload: Mapping[str, Any],
    headers: Mapping[str, str],
    timeout: float = 300,
) -> BinaryIO:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request_headers = {"Content-Type": "application/json", **headers}
    request = Request(url, data=body, headers=request_headers, method="POST")
    try:
        return urlopen(request, timeout=timeout)
    except HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")
        raise HttpError(error.code, body) from error


def iter_server_sent_events(lines: Iterable[bytes]) -> Iterator[dict[str, Any]]:
    data_lines: list[str] = []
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


def _parse_event(data_lines: list[str]) -> dict[str, Any] | None:
    data = "\n".join(data_lines)
    if data == "[DONE]":
        return None
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object in server-sent event")
    return value
