from pathlib import Path

import pytest

from clive.tools.clipboard import CopyTool
from clive.tools.clipboard import PasteTool
from clive.tools.result import ToolResult
from tests.tool_server import execute_tool


class MemoryClipboard:
    def __init__(self, data=b"", mime="text/plain"):
        self.data = data
        self.mime = mime

    def read(self):
        return self.data, self.mime

    def copy(self, data, mime="text/plain"):
        self.data = data
        self.mime = mime
        return "memory"


def result(tool, arguments):
    return execute_tool(tool, arguments).details


@pytest.mark.parametrize(
    ("data", "mime"),
    [
        (b"", "text/plain"),
        (b"hello\r\n", "text/plain"),
        (b"\xff\x00\x1b[2J", "image/png"),
    ],
)
def test_paste_records_content_in_declared_format(tmp_path, data, mime):
    tool = PasteTool(MemoryClipboard(data, mime), tmp_path, max_bytes=1024)
    value = result(tool, {})
    path = Path(value["output_path"])

    assert path.parent == tmp_path / "command_outputs"
    assert path.read_bytes() == data
    assert value["bytes"] == len(data)
    assert value["output_display"] == "reference"
    assert "output" not in value
    assert path.stat().st_mode & 0o777 == 0o600


def test_terminal_capture_and_native_paste_share_recording(tmp_path):
    tool = PasteTool(MemoryClipboard(b"same"), tmp_path, max_bytes=1024)
    first = tool.capture(b"same")
    second = result(tool, {})

    assert first["output_path"] != second["output_path"]
    assert Path(first["output_path"]).read_bytes() == b"same"
    assert Path(second["output_path"]).read_bytes() == b"same"


def test_copy_file_means_contents_not_filename(tmp_path):
    clipboard = MemoryClipboard()
    source = tmp_path / "input.bin"
    source.write_bytes(b"\xff\x00")
    tool = CopyTool(clipboard, tmp_path, max_bytes=1024)

    value = result(tool, {"path": str(source), "mime": "image/png"})

    assert value["status"] == "ok"
    assert clipboard.data == b"\xff\x00"
    assert clipboard.mime == "image/png"


@pytest.mark.parametrize("arguments", [{}, {"text": "a", "path": "b"}])
def test_invalid_copy_does_not_change_clipboard(tmp_path, arguments):
    clipboard = MemoryClipboard(b"keep")
    value = result(CopyTool(clipboard, tmp_path, max_bytes=10), arguments)
    assert "error" in value
    assert clipboard.data == b"keep"


def test_copy_text_and_empty_text_are_exact(tmp_path):
    clipboard = MemoryClipboard(b"old")
    tool = CopyTool(clipboard, tmp_path, max_bytes=1024)
    for text in ("hello\n", ""):
        assert result(tool, {"text": text})["status"] == "ok"
        assert clipboard.data == text.encode()


def test_size_limit_rejects_without_truncation(tmp_path):
    clipboard = MemoryClipboard(b"12345")
    tool = PasteTool(clipboard, tmp_path, max_bytes=4)
    assert "error" in result(tool, {})
    assert not list(tmp_path.glob("command_outputs/*"))
    copy = CopyTool(clipboard, tmp_path, max_bytes=4)
    assert "error" in result(copy, {"text": "oversized"})
    assert clipboard.data == b"12345"


def test_copy_invocation_does_not_echo_text(tmp_path):
    tool = CopyTool(MemoryClipboard(), tmp_path, max_bytes=1024)
    shown = tool.render_invocation({"key": "copy-code", "text": "secret"})
    assert "secret" not in shown
    assert "bytes=6" in shown


def test_copy_filtered_output_uses_normal_result_presentation(tmp_path):
    tool = CopyTool(MemoryClipboard(), tmp_path, max_bytes=1024)
    path = tmp_path / "command_outputs" / "filtered_output.log"
    shown = tool.present(
        {}, ToolResult.from_details({"status": "ok", "output_path": str(path)})
    ).render()
    assert "filtered_output.log" in shown
