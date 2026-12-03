import io
from contextlib import redirect_stdout

import pytest

from clive.output_artifacts import write_output
from clive.providers.http import Cancellation
from clive.session.exchange import consume_response
from clive.session.rendering import display_xml
from clive.session.rendering import print_header
from clive.session.rendering import ResponsePresentation
from clive.terminal.output import PlainSessionOutput
from tests.terminal.test_input import PtyProcess

_ROUTING_PROGRAM = """
import io
from contextlib import redirect_stdout
from clive.session.rendering import display_xml
from tests.terminal.fixtures import editing_terminal

captured = io.StringIO()
with editing_terminal("") as (editor, renderer):
    with redirect_stdout(captured):
        submission = editor.read()
        assert submission.text == "hello"
        renderer.commit_submission(submission)
        display_xml(
            "<response>explicit response</response>",
            True, None, output=renderer,
        )
        renderer.flush()
assert captured.getvalue() == "", captured.getvalue()
print("ROUTING COMPLETE")
"""

_RAW_CHUNKS_PROGRAM = """
from tests.terminal.fixtures import renderer_for
import sys
from clive.worker_thread import Shutdown
with Shutdown() as shutdown:
    with renderer_for(sys.stdout, shutdown, 2) as output:
        output.write_command_output(b"first")
        output.write_command_output(b"second\\n")
"""


_OUTPUT_CURSOR_PROGRAM = """
from clive.terminal.input import raw_terminal_input
from tests.terminal.fixtures import renderer_for
import sys
from clive.worker_thread import Shutdown

with Shutdown() as shutdown, raw_terminal_input():
    with renderer_for(sys.stdout, shutdown, 2) as out:
        out.start_editing("")
        out.render("draft", 5)
        out.write("xy\\x1b[4C")
        out.flush()
        out.write_command_output(b"!")
        out.write("\\x1b[2D?")
        out.flush()
        out.write_command_output(b"!\\n")
"""


def test_editor_restores_cursor_after_authored_and_native_movements():
    terminal = PtyProcess(_OUTPUT_CURSOR_PROGRAM, rows=5, columns=20)
    try:
        assert terminal.wait() == 0
        assert terminal.visible_lines()[0] == "xy   ?!"
    finally:
        terminal.close()


@pytest.mark.parametrize("color", [False, True])
def test_rendering_uses_explicit_destination(color, tmp_path):
    destination = io.StringIO()
    unrelated = io.StringIO()

    class Auth:
        is_authenticated = True

    def response():
        yield {"type": "text", "text": "streamed"}
        yield {"type": "content_end"}
        return {"output": [], "usage": {}}

    with redirect_stdout(unrelated):
        display_xml(
            "<response>direct</response>", color, None, output=destination
        )
        presentation = ResponsePresentation(
            io.BytesIO(), color=color, pygments_style=None, output=destination
        )
        consume_response(response(), presentation, Cancellation())
        print_header(
            Auth(), tmp_path, "test", "model", None, color, output=destination
        )
    assert unrelated.getvalue() == ""
    assert "direct" in destination.getvalue()
    assert "streamed" in destination.getvalue()
    assert "CLIVE" in destination.getvalue()


def test_plain_output_borrows_stream_and_preserves_raw_bytes():
    binary = io.BytesIO()
    stream = io.TextIOWrapper(binary, encoding="utf-8")
    output = PlainSessionOutput(stream)
    other = io.StringIO()
    raw = b"\xff\x1b[31mred\r\x1b[0m\n"
    with redirect_stdout(other):
        output.write("before\n")
        output.begin_waiting(1)
        output.write_command_output(raw)
        output.end_waiting()
        output.write("after\n")
        output.flush()
    assert not output.supports_waiting
    assert binary.getvalue() == b"before\n" + raw + b"after\n"
    assert other.getvalue() == ""
    assert not stream.closed


def test_plain_output_does_not_decode_bytes_for_text_only_stream():
    stream = io.StringIO()
    output = PlainSessionOutput(stream)
    with pytest.raises(OSError, match="byte channel"):
        output.write_command_output(b"\xff")
    assert stream.getvalue() == ""


def test_plain_output_replay_preserves_raw_bytes(tmp_path):
    binary = io.BytesIO()
    stream = io.TextIOWrapper(binary, encoding="utf-8")
    raw = b"\xff\x1b[31mred\x1b[0m\n"
    write_output(tmp_path / "raw.log", raw, kind="terminal")
    output = PlainSessionOutput(stream)
    display_xml(
        '<command-output path="raw.log"/>',
        color=True,
        pygments_style=None,
        base_directory=tmp_path,
        output=output,
    )
    assert binary.getvalue() == raw


def test_explicit_renderer_keeps_editor_and_output_during_stdout_capture():
    terminal = PtyProcess(_ROUTING_PROGRAM)
    try:
        terminal.read_until(b"\x1b[?2004h")
        terminal.write(b"hello\r")
        terminal.read_until(b"ROUTING COMPLETE")
        assert terminal.wait() == 0
        assert any(
            "explicit response" in line for line in terminal.visible_lines()
        )
    finally:
        terminal.close()


def test_renderer_does_not_insert_newlines_between_raw_chunks():
    terminal = PtyProcess(_RAW_CHUNKS_PROGRAM)
    try:
        assert terminal.wait() == 0
        assert terminal.visible_lines()[0] == "firstsecond"
    finally:
        terminal.close()
