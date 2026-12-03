import base64
import io
import json
from pathlib import Path

import pytest

from clive.providers.anthropic import _messages
from clive.providers.content import responses_input
from clive.providers.context import portable_context
from clive.providers.general import _chat_messages
from clive.session.loop import _record_tool_output
from clive.tools.catalog import ToolCatalog
from clive.tools.mcp import mcp_result
from clive.tools.mcp_service import McpCallTool
from tests.mcp_support import mcp_arguments
from tests.mcp_support import ResponseService
from tests.tool_server import run_tool


class RecordingHistory:
    def __init__(self):
        self.items = []

    def append(self, item):
        self.items.append(item)


def test_real_mcp_image_adapter_reaches_the_model(tmp_path):
    image = b"\x89PNG\r\n\x1a\nimage"
    raw = {
        "content": [
            {
                "type": "image",
                "mimeType": "image/png",
                "data": base64.b64encode(image).decode("ascii"),
            }
        ]
    }
    result = mcp_result(raw, tmp_path / "generated_images")
    history = RecordingHistory()
    _record_tool_output(
        history,
        io.BytesIO(),
        {"name": "mcp_call", "call_id": "call-1", "arguments": "{}"},
        result,
        tmp_path,
        color=False,
        pygments_style="default",
        path_display=None,
        arguments={},
        output=io.StringIO(),
        tool=McpCallTool(None),
        display=False,
    )

    model_content = history.items[0]["output"]
    assert model_content[0]["type"] == "input_image"
    assert Path(model_content[0]["image_path"]).read_bytes() == image


@pytest.mark.parametrize("mime", ["image/png", "image/jpeg"])
def test_mcp_image_is_journalled_by_path_and_encoded_for_models(tmp_path, mime):
    folder = tmp_path / "generated_images"
    signature = b"\x89PNG\r\n\x1a\n" if mime == "image/png" else b"\xff\xd8\xff"
    encoded = base64.b64encode(signature + b"image").decode("ascii")
    result = mcp_result(
        {
            "content": [
                {"type": "image", "mimeType": mime, "data": encoded},
                {"type": "text", "text": "saved image"},
            ]
        },
        folder,
    )
    (path,) = folder.iterdir()
    history = RecordingHistory()
    prefix = io.BytesIO()
    _record_tool_output(
        history,
        prefix,
        {"name": "mcp_call", "call_id": "call-1", "arguments": "{}"},
        result,
        tmp_path,
        color=False,
        pygments_style="default",
        path_display=None,
        arguments={},
        output=io.StringIO(),
        tool=McpCallTool(None),
        display=False,
    )
    expected = [
        {"type": "input_image", "image_path": str(path), "mime": mime},
        {"type": "input_text", "text": "saved image"},
    ]
    assert history.items == [
        {
            "type": "function_call_output",
            "call_id": "call-1",
            "output": expected,
        }
    ]
    assert encoded.encode("ascii") not in prefix.getvalue()
    assert "base64" not in json.dumps(history.items)

    wire = responses_input(history.items)
    assert wire[0]["output"] == [
        {"type": "input_image", "image_url": f"data:{mime};base64,{encoded}"},
        {"type": "input_text", "text": "saved image"},
    ]
    assert history.items[0]["output"] == expected

    context = portable_context(
        [
            {
                "type": "function_call",
                "call_id": "call-1",
                "name": "mcp_call",
                "arguments": "{}",
            },
            *history.items,
        ],
        allow_images=True,
    )
    assert context[1]["output"] == expected
    assert _messages(context)[0][-1] == {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "call_0",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": mime,
                            "data": encoded,
                        },
                    },
                    {"type": "text", "text": "saved image"},
                ],
            }
        ],
    }
    assert _chat_messages(context, "")[-2:] == [
        {"role": "tool", "tool_call_id": "call_0", "content": "saved image"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Images from tool results:"},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{encoded}"},
                },
            ],
        },
    ]


def test_mcp_response_cannot_select_an_image_path_outside_session(tmp_path):
    outside = tmp_path.parent / "image.png"
    result = json.dumps({
        "mcp_image_content": [
            {"type": "image", "image_path": str(outside), "mime": "image/png"}
        ]
    })
    normalized = mcp_result({"content": [{"type": "text", "text": result}]})

    assert normalized.model_content is None
    assert normalized.text == result


class MalformedImageConnection:
    def call(self, _name, _arguments, _cancel):
        return {"content": [{"type": "image", "mimeType": ["image/png"]}]}


def test_malformed_mcp_image_mime_fails_without_crashing_session(tmp_path):
    folder = tmp_path / "generated_images"
    client = ToolCatalog([
        McpCallTool(ResponseService(MalformedImageConnection(), folder))
    ])
    arguments = mcp_arguments(
        "remote", "image", "revision", expect={"expected_bytes": 1000}
    )

    result = run_tool(client, "mcp_call", arguments)

    assert result.failed
    assert result.model_content is None
    history = RecordingHistory()
    _record_tool_output(
        history,
        io.BytesIO(),
        {"name": "mcp_call", "call_id": "call-1"},
        result,
        tmp_path,
        color=False,
        pygments_style="default",
        path_display=None,
        arguments=arguments,
        output=io.StringIO(),
        tool=McpCallTool(None),
        display=False,
    )
    assert "unsupported MCP image MIME" in history.items[0]["output"]


def test_failed_mcp_image_call_remains_a_failure(tmp_path):
    raw = {
        "content": [
            {
                "type": "image",
                "mimeType": "image/png",
                "data": base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii"),
            },
            {"type": "text", "text": "The image could not be generated"},
        ],
        "isError": True,
    }
    result = mcp_result(raw, tmp_path / "generated_images")
    assert result.failed
    assert result.model_content is None


def test_untrusted_image_envelope_remains_the_original_tool_text(tmp_path):
    text = json.dumps({"mcp_image_content": "untrusted remote value"})
    result = mcp_result({"content": [{"type": "text", "text": text}]})
    history = RecordingHistory()
    _record_tool_output(
        history,
        io.BytesIO(),
        {"name": "mcp_call", "call_id": "call-1", "arguments": "{}"},
        result,
        tmp_path,
        color=False,
        pygments_style="default",
        path_display=None,
        arguments={},
        output=io.StringIO(),
        tool=McpCallTool(None),
        display=False,
    )

    assert history.items[0]["output"] == text


def test_chat_images_follow_all_parallel_tool_replies(tmp_path):
    image = tmp_path / "picture.png"
    image.write_bytes(b"image")
    calls = [
        {
            "type": "function_call",
            "name": "mcp_call",
            "call_id": call_id,
            "arguments": "{}",
        }
        for call_id in ("a", "b")
    ]
    image_output = [
        {"type": "input_image", "image_path": str(image), "mime": "image/png"}
    ]
    replies = [
        {
            "type": "function_call_output",
            "call_id": "a",
            "output": image_output,
        },
        {
            "type": "function_call_output",
            "call_id": "b",
            "output": "other result",
        },
    ]
    messages = _chat_messages([*calls, *replies], "")
    assert [message["role"] for message in messages] == [
        "assistant",
        "tool",
        "tool",
        "user",
    ]
    assert messages[-1]["content"][-1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,aW1hZ2U="},
    }


def test_mcp_image_result_requires_opted_in_portable_image_context(tmp_path):
    image = tmp_path / "image.png"
    source = [
        {
            "type": "function_call",
            "call_id": "call-1",
            "name": "mcp_call",
            "arguments": "{}",
        },
        {
            "type": "function_call_output",
            "call_id": "call-1",
            "output": [
                {
                    "type": "input_image",
                    "image_path": str(image),
                    "mime": "image/png",
                }
            ],
        },
    ]
    with pytest.raises(ValueError, match="requires image context"):
        portable_context(source)


def test_ordinary_text_tool_output_keeps_its_original_representation():
    source = [
        {
            "type": "function_call",
            "call_id": "id",
            "name": "read",
            "arguments": "{}",
        },
        {"type": "function_call_output", "call_id": "id", "output": "hello"},
    ]
    assert responses_input(source) == source
    assert portable_context(source)[1]["output"] == "hello"
    result = mcp_result({"content": [{"type": "text", "text": "hello"}]})
    assert result.text == "hello"
    assert result.model_content is None
