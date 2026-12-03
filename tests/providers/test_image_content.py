import io
import json
import queue
from copy import deepcopy
from http.server import BaseHTTPRequestHandler

import pytest

from clive.providers.anthropic import _messages
from clive.providers.anthropic import MessagesClient
from clive.providers.content import responses_input
from clive.providers.general import _chat_messages
from clive.providers.general import ChatCompletionsClient
from clive.providers.http import Cancellation
from clive.providers.openai import ResponsesClient
from tests.providers.http_support import http_transport
from tests.providers.http_support import running_server


@pytest.fixture
def image_parts(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.write_bytes(b"\x00\xff")
    second.write_bytes(b"abc")
    return [
        {"type": "input_text", "text": "before "},
        {"type": "input_image", "image_path": str(first), "mime": "image/png"},
        {"type": "input_text", "text": " between "},
        {
            "type": "input_image",
            "image_path": str(second),
            "mime": "image/jpeg",
        },
        {"type": "input_text", "text": " after"},
    ]


def test_responses_images_are_encoded_only_in_wire_copy(image_parts):
    items = [{"role": "user", "content": image_parts}]
    original = deepcopy(items)

    wire = responses_input(items)

    assert wire == [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "before "},
                {
                    "type": "input_image",
                    "image_url": "data:image/png;base64,AP8=",
                },
                {"type": "input_text", "text": " between "},
                {
                    "type": "input_image",
                    "image_url": "data:image/jpeg;base64,YWJj",
                },
                {"type": "input_text", "text": " after"},
            ],
        }
    ]
    assert items == original
    assert "base64" not in json.dumps(items)


def test_chat_images_keep_text_and_image_order(image_parts):
    items = [{"role": "user", "content": image_parts}]
    original = deepcopy(items)

    assert _chat_messages(items, "system") == [
        {"role": "system", "content": "system"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "before "},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,AP8="},
                },
                {"type": "text", "text": " between "},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/jpeg;base64,YWJj"},
                },
                {"type": "text", "text": " after"},
            ],
        },
    ]
    assert items == original


def test_anthropic_images_use_explicit_base64_sources(image_parts):
    items = [{"role": "user", "content": image_parts}]
    original = deepcopy(items)

    assert _messages(items)[0] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "before "},
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": "AP8=",
                    },
                },
                {"type": "text", "text": " between "},
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/jpeg",
                        "data": "YWJj",
                    },
                },
                {"type": "text", "text": " after"},
            ],
        }
    ]
    assert items == original


@pytest.mark.parametrize("mime", ["image/gif", "image/webp"])
def test_gif_and_webp_mimes_are_declared_not_sniffed(tmp_path, mime):
    path = tmp_path / "image"
    path.write_bytes(b"abc")
    items = [
        {
            "role": "user",
            "content": [
                {"type": "input_image", "image_path": str(path), "mime": mime}
            ],
        }
    ]
    assert responses_input(items)[0]["content"] == [
        {"type": "input_image", "image_url": f"data:{mime};base64,YWJj"}
    ]


def test_text_only_payloads_remain_unchanged():
    items = [
        {
            "role": "developer",
            "content": [
                {"type": "input_text", "text": "a"},
                {"type": "input_text", "text": "b"},
            ],
        }
    ]
    assert responses_input(items) == items
    assert _chat_messages(items, "") == [{"role": "user", "content": "ab"}]
    assert _messages(items)[0] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "a"},
                {"type": "text", "text": "b"},
            ],
        }
    ]


@pytest.mark.parametrize("convert", [responses_input, _messages])
def test_unsupported_image_mime_fails_before_file_read(convert):
    items = [
        {
            "role": "user",
            "content": [
                {
                    "type": "input_image",
                    "image_path": "/missing",
                    "mime": "image/tiff",
                }
            ],
        }
    ]
    with pytest.raises(ValueError, match="unsupported image MIME"):
        convert(items)


def test_chat_unsupported_image_mime_is_not_silently_dropped():
    items = [
        {
            "role": "user",
            "content": [
                {
                    "type": "input_image",
                    "image_path": "/missing",
                    "mime": "image/tiff",
                }
            ],
        }
    ]
    with pytest.raises(ValueError, match="unsupported image MIME"):
        _chat_messages(items, "")


def test_missing_image_file_is_explicit(tmp_path):
    items = [
        {
            "role": "user",
            "content": [
                {
                    "type": "input_image",
                    "image_path": str(tmp_path / "missing"),
                    "mime": "image/png",
                }
            ],
        }
    ]
    with pytest.raises(FileNotFoundError):
        responses_input(items)


def test_empty_image_is_rejected(tmp_path):
    path = tmp_path / "empty.png"
    path.write_bytes(b"")
    items = [
        {
            "role": "user",
            "content": [
                {
                    "type": "input_image",
                    "image_path": str(path),
                    "mime": "image/png",
                }
            ],
        }
    ]
    with pytest.raises(ValueError, match="image file is empty"):
        responses_input(items)


def test_relative_image_path_is_rejected():
    items = [
        {
            "role": "user",
            "content": [
                {
                    "type": "input_image",
                    "image_path": "relative.png",
                    "mime": "image/png",
                }
            ],
        }
    ]
    with pytest.raises(ValueError, match="image_path must be absolute"):
        responses_input(items)


def test_non_message_responses_items_are_unchanged():
    items = [
        {"type": "reasoning", "summary": [], "encrypted_content": "opaque"},
        {
            "type": "function_call",
            "call_id": "a",
            "name": "read",
            "arguments": "{}",
        },
        {"type": "function_call_output", "call_id": "a", "output": "result"},
    ]
    assert responses_input(items) == items


@pytest.mark.parametrize("protocol", ["responses", "chat", "anthropic"])
def test_actual_request_encodes_image_without_mutating_journal(
    image_parts, protocol
):
    received = queue.Queue()
    endings = {
        "responses": (
            b'data: {"type":"response.completed","response":{"output":[]}}\n\n'
        ),
        "chat": b"data: [DONE]\n\n",
        "anthropic": (
            b'data: {"type":"message_start","message":{"id":"r",'
            b'"usage":{"input_tokens":0,"output_tokens":0}}}\n\n'
            b'data: {"type":"message_stop"}\n\n'
        ),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.put(
                json.load(
                    io.BytesIO(
                        self.rfile.read(int(self.headers["Content-Length"]))
                    )
                )
            )
            body = endings[protocol]
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    items = [{"role": "user", "content": image_parts}]
    original = deepcopy(items)
    with running_server(Handler, timeout=2) as endpoint:
        if protocol == "responses":
            client = ResponsesClient(
                endpoint,
                {},
                request_encoding="identity",
                retry_delays_seconds=(0,),
                timeout_seconds=2,
                transport_options=http_transport(),
            )
            stream = client.stream_text(
                cancel=Cancellation(),
                model="test",
                input_items=items,
                instructions="",
                reasoning_effort="low",
            )
        elif protocol == "chat":
            client = ChatCompletionsClient(
                endpoint,
                {},
                retry_delays_seconds=(0,),
                timeout_seconds=2,
                transport_options=http_transport(),
            )
            stream = client.stream_text(
                cancel=Cancellation(),
                model="test",
                input_items=items,
                instructions="",
                reasoning_effort="low",
            )
        else:
            client = MessagesClient(
                endpoint,
                {},
                retry_delays_seconds=(0,),
                timeout_seconds=2,
                transport_options=http_transport(),
            )
            stream = client.stream_text(
                cancel=Cancellation(),
                model="test",
                messages=_messages(items)[0],
                system_prompt="",
                max_tokens=100,
            )
        try:
            list(stream)
        finally:
            client.close()
    wire = received.get(timeout=1)
    encoded = json.dumps(wire)
    assert "AP8=" in encoded
    assert "YWJj" in encoded
    assert "image_path" not in encoded
    assert items == original
