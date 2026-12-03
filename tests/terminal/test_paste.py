import os
import threading
from contextlib import contextmanager

import pytest

from clive.completion import default_engine
from clive.constants import EOF_KEY
from clive.input_history import InputHistory
from clive.terminal.input import RawTerminalInput
from clive.terminal.input import TerminalEditor
from clive.terminal.paste import CapturedPaste
from clive.terminal.paste import inline_paste_text
from clive.terminal.paste import InputWakeup
from clive.terminal.paste import PasteReader
from clive.tools.clipboard import PasteTool
from tests.terminal.test_input import PtyProcess


class PasteSettings:
    def __init__(
        self,
        inline_max_bytes=4096,
        inline_max_lines=10,
        max_bytes=67108864,
        burst_gap_seconds=0.01,
        burst_min_bytes=8,
        burst_idle_seconds=0.05,
        receive_timeout_seconds=0.2,
    ):
        self.inline_max_bytes = inline_max_bytes
        self.inline_max_lines = inline_max_lines
        self.max_bytes = max_bytes
        self.burst_gap_seconds = burst_gap_seconds
        self.burst_min_bytes = burst_min_bytes
        self.burst_idle_seconds = burst_idle_seconds
        self.receive_timeout_seconds = receive_timeout_seconds


def settings(**overrides):
    return PasteSettings(**overrides)


@contextmanager
def input_pipe(config=None):
    read, write = os.pipe()
    reader = PasteReader(
        read,
        settings() if config is None else config,
        input_poll_seconds=0.01,
        escape_sequence_seconds=0.03,
    )
    try:
        yield reader, write
    finally:
        os.close(read)
        os.close(write)


def frame(data):
    return b"\x1b[200~" + data + b"\x1b[201~"


def test_idle_reader_wakes_without_consuming_subsequent_input():
    with input_pipe() as (reader, write):
        with pytest.raises(InputWakeup):
            reader.next_input(wakeup=lambda: True)
        os.write(write, b"x")

        assert reader.next_input(wakeup=lambda: False) == "x"


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"", ""),
        (b"hello\r\nworld\r", "hello\nworld\n"),
        ("a\u200d\u0301界".encode(), "a\u200d\u0301界"),
        (b"x" * 4096, "x" * 4096),
        (b"x" * 4097, None),
        (b"\n" * 9, "\n" * 9),
        (b"\n" * 10, None),
        (b"\xff", None),
        (b"\xe2\x82", None),
        (b"a\x00b", None),
        (b"\x1b[31mred", None),
        ("\u0085".encode(), None),
    ],
)
def test_inline_policy(data, expected):
    assert inline_paste_text(data, settings()) == expected


@pytest.mark.parametrize("data", [b"", b"\xff\x00\x03\r\x1b[A", b"a\r\nb"])
def test_framed_capture_preserves_bytes_and_trailing_keys(data):
    with input_pipe() as (reader, write):
        os.write(write, frame(data) + b"\r\r")
        result = reader.next_input()
        assert isinstance(result, CapturedPaste)
        assert result.data == data
        assert result.error is None
        assert reader.next_input() == "\r"
        assert reader.next_input() == "\r"


def test_half_megabyte_capture_is_complete():
    payload = b"unique-no-echo\xff\x00" * 32768
    with input_pipe() as (reader, write):
        writer = threading.Thread(
            target=write_all, args=(write, frame(payload))
        )
        writer.start()
        try:
            result = reader.next_input()
            assert result.data == payload
        finally:
            writer.join(timeout=5)
        assert not writer.is_alive()


def write_all(descriptor, data):
    position = 0
    while position < len(data):
        position += os.write(descriptor, data[position:])


def test_fast_unbracketed_text_is_one_paste_including_newlines():
    with input_pipe() as (reader, write):
        os.write(write, b"many words\r\nsecond line\r")
        result = reader.next_input()
        assert isinstance(result, CapturedPaste)
        assert result.data == b"many words\r\nsecond line\r"


def test_short_typing_and_repeated_enter_are_keys():
    with input_pipe() as (reader, write):
        os.write(write, b"abc\r\r")
        assert [reader.next_input() for _ in range(5)] == list("abc\r\r")
        os.write(write, b"z")
        assert reader.next_input() == "z"


def test_escape_keys_are_not_speed_detected_as_paste():
    with input_pipe() as (reader, write):
        os.write(write, b"\x1b[A\x1b[D\x1b[13;2u")
        assert reader.next_input() == b"[A"
        assert reader.next_input() == b"[D"
        assert reader.next_input() == b"[13;2u"


def test_bracketed_frame_takes_precedence_after_typing():
    with input_pipe() as (reader, write):
        os.write(write, b"abc" + frame(b"\xff") + b"\r")
        assert [reader.next_input() for _ in range(3)] == list("abc")
        assert reader.next_input().data == b"\xff"
        assert reader.next_input() == "\r"


def test_oversize_frame_is_drained_without_executing_tail():
    with input_pipe(settings(max_bytes=8)) as (reader, write):
        os.write(write, frame(b"0123456789\x03\r") + b"\r")
        result = reader.next_input()
        assert result.data == b""
        assert "limit" in result.error
        assert reader.next_input() == "\r"


def test_missing_frame_end_reports_error_and_quarantines_late_tail():
    with input_pipe() as (reader, write):
        os.write(write, b"\x1b[200~unfinished")
        result = reader.next_input()
        assert "timed out" in result.error
        os.write(write, b"\r/exit\r\x1b[201~x")
        assert reader.next_input() == "x"


def test_stopped_capture_does_not_wait_for_frame_timeout():
    with input_pipe() as (reader, write):
        os.write(write, b"\x1b[200~unfinished")
        stop = threading.Event()
        stop.set()
        with pytest.raises(InterruptedError):
            reader.next_input(stop)


class Renderer:
    def __init__(self):
        self.renders = []
        self.messages = []
        self.submitted = False

    def render(self, text, cursor, suggestions=()):
        self.renders.append((text, cursor, suggestions))

    def write(self, text):
        self.messages.append(text)

    def submit(self, submission):
        self.submitted = True


class CaptureCommand:
    def __init__(self, path):
        self.path = path

    def capture(self, data):
        self.path.write_bytes(data)
        return {"output_path": str(self.path), "bytes": len(data)}


def editor_with_paste(command, config=None):
    renderer = Renderer()
    editor = TerminalEditor(
        "",
        renderer,
        input_history=InputHistory(),
        completion_engine=default_engine(),
        stop=None,
        terminal_input=object(),
        input_poll_seconds=0.01,
        escape_sequence_seconds=0.03,
        paste_command=command,
        paste_config=settings() if config is None else config,
    )
    return editor, renderer


def test_captured_paste_inserts_only_compact_marker_at_cursor(tmp_path):
    path = tmp_path / "command_outputs" / "test_output.log"
    path.parent.mkdir()
    editor, renderer = editor_with_paste(CaptureCommand(path))
    editor._handle_key("a", object())
    editor._handle_key("b", object())
    editor._handle_key("LEFT", object())
    data = b"secret\xff\x00\x03\x1b[A"
    editor._handle_key(CapturedPaste(data), object())
    assert path.read_bytes() == data
    marker = f"[pasted {path.name}]"
    assert renderer.renders[-1][:2] == (f"a{marker}b", 1 + len(marker))
    assert renderer.messages == []
    assert not renderer.submitted
    assert all("secret" not in row[0] for row in renderer.renders)
    assert editor._handle_key("\r", object()).text == f"a{marker}b"


def test_small_multiline_paste_bypasses_completion_and_never_submits(tmp_path):
    editor, renderer = editor_with_paste(CaptureCommand(tmp_path / "unused"))
    editor._handle_key(CapturedPaste(b"a\r\nb\t"), object())
    assert renderer.renders[-1][0] == "a\nb\t"
    assert not renderer.submitted
    assert not (tmp_path / "unused").exists()


def test_ctrl_v_stages_compact_image_marker_without_notification(tmp_path):
    class Clipboard:
        def read(self):
            return b"image\x00\xff", "image/png"

    command = PasteTool(Clipboard(), tmp_path, max_bytes=1024)
    editor, renderer = editor_with_paste(command)
    editor._handle_key("draft", object())
    editor._handle_key("LEFT", object())
    editor._handle_key("\x16", object())

    files = list((tmp_path / "command_outputs").glob("*.png"))
    assert len(files) == 1
    assert files[0].read_bytes() == b"image\x00\xff"
    marker = f"[pasted {files[0].name}]"
    assert renderer.renders[-1][:2] == (f"draf{marker}t", 4 + len(marker))
    assert renderer.messages == []
    assert str(tmp_path) not in renderer.renders[-1][0]
    assert not renderer.submitted


def test_paste_write_failure_preserves_draft_and_reports_without_echo(tmp_path):
    editor, renderer = editor_with_paste(CaptureCommand(tmp_path / "missing/x"))
    editor._handle_key("d", object())
    editor._handle_key(CapturedPaste(b"secret\xff"), object())
    assert renderer.renders[-1][0] == "d"
    assert "paste failed" in "".join(renderer.messages)
    assert "secret" not in "".join(renderer.messages)


def test_terminal_reader_retains_trailing_input_between_editors():
    read, write = os.pipe()
    terminal = RawTerminalInput(read)
    try:
        first = terminal.paste_reader(
            settings(), input_poll_seconds=0.01, escape_sequence_seconds=0.03
        )
        os.write(write, frame(b"one") + b"\r" + frame(b"two"))
        assert first.next_input().data == b"one"
        assert first.next_input() == "\r"
        second = terminal.paste_reader(
            settings(), input_poll_seconds=0.01, escape_sequence_seconds=0.03
        )
        assert second is first
        assert second.next_input().data == b"two"
    finally:
        os.close(write)
        assert first.next_input() == EOF_KEY
        os.close(read)


class ChunkedReader(PasteReader):
    def __init__(self, chunks):
        super().__init__(
            -1,
            settings(),
            input_poll_seconds=0.01,
            escape_sequence_seconds=0.03,
        )
        self.chunks = iter(chunks)

    def _receive(self, timeout_seconds, stop):
        del timeout_seconds
        self._check_stop(stop)
        chunk = next(self.chunks, b"")
        self._pending.extend(chunk)
        self._eof = not chunk
        return bool(chunk)


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 4, 5, 6, 7])
def test_split_delimiters_and_utf8_preserve_exact_bytes(chunk_size):
    data = "a界\u200d\u0301\r\n".encode() + b"\xff\x00\x1b[A"
    wire = frame(data) + b"\r"
    reader = ChunkedReader([
        wire[index : index + chunk_size]
        for index in range(0, len(wire), chunk_size)
    ])
    assert reader.next_input().data == data
    assert reader.next_input() == "\r"


def test_timeout_recovers_at_next_bracketed_paste():
    with input_pipe() as (reader, write):
        os.write(write, b"\x1b[200~incomplete")
        assert reader.next_input().error is not None
        os.write(write, b"late\r/exit\r" + frame(b"fresh") + b"\r")
        assert reader.next_input().data == b"fresh"
        assert reader.next_input() == "\r"


def test_oversize_unbracketed_burst_is_rejected_then_typing_resumes():
    with input_pipe(settings(max_bytes=8)) as (reader, write):
        os.write(write, b"123456789\r/exit\r")
        assert "limit" in reader.next_input().error
        os.write(write, b"a")
        assert reader.next_input() == "a"


def test_unbracketed_timeout_discards_until_idle_then_recovers():
    with input_pipe(settings(receive_timeout_seconds=0.000000001)) as (
        reader,
        write,
    ):
        os.write(write, b"123456789\r/exit\r")
        assert "timed out" in reader.next_input().error
        assert reader.next_input().data == b""
        os.write(write, b"a")
        assert reader.next_input() == "a"


def test_binary_paste_through_real_pty_never_echoes_payload(tmp_path):
    path = tmp_path / "captured.log"
    program = f"""
from pathlib import Path
from tests.terminal.fixtures import editing_terminal

class Command:
    def capture(self, data):
        Path({str(path)!r}).write_bytes(data)
        return {{'output_path': {str(path)!r}, 'bytes': len(data)}}

class PasteConfig:
    inline_max_bytes = 4096
    inline_max_lines = 10
    max_bytes = 67108864
    burst_gap_seconds = 0.01
    burst_min_bytes = 8
    burst_idle_seconds = 0.05
    receive_timeout_seconds = 0.2

with editing_terminal(
    '', paste_command=Command(), paste_config=PasteConfig()
) as pair:
    editor, renderer = pair
    submission = editor.read()
    assert submission.text == '[pasted captured.log]'
    renderer.commit_submission(submission)
print('SUBMITTED', flush=True)
"""
    terminal = PtyProcess(program)
    payload = b"PRIVATE-BINARY-PAYLOAD\xff\x00\x03\x1b[2J\r"
    try:
        terminal.read_until(b"\x1b[?2004h")
        terminal.write(frame(payload))
        terminal.read_until(b"[pasted captured.log]")
        assert b"PRIVATE-BINARY-PAYLOAD" not in terminal.output
        assert b"SUBMITTED" not in terminal.output
        assert path.read_bytes() == payload
        terminal.write(b"\r")
        assert terminal.wait() == 0
        assert b"PRIVATE-BINARY-PAYLOAD" not in terminal.output
    finally:
        terminal.close()
