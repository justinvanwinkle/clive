import codecs
import fcntl
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import termios
import time
import unicodedata
from contextlib import suppress

import pyte
import pytest

from clive.constants import CTRL_Z
from clive.constants import INTERRUPT_KEY_BYTES
from clive.terminal.input import RawTerminalInput
from clive.terminal.input import TerminalEditor

ENTRY_BACKGROUND = b"\x1b[48;2;24;24;24m"
ERASE_TO_LINE_END = b"\x1b[K"
ENTRY_BACKGROUND_COLOR = "181818"
EDITING_STARTED = b"\x1b[?2004h"
SYNCHRONIZED_OUTPUT_START = b"\x1b[?2026h"
SYNCHRONIZED_OUTPUT_END = b"\x1b[?2026l"


class PtyProcess:
    def __init__(self, program, *, rows=24, columns=80, pass_fds=()):
        self._rows = rows
        self._columns = columns
        self._master, slave = pty.openpty()
        self._set_window_size(slave, rows, columns)
        self.process = subprocess.Popen(
            [sys.executable, "-c", program],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            close_fds=True,
            pass_fds=pass_fds,
        )
        os.close(slave)
        self.output = bytearray()
        self.screen = pyte.Screen(columns, rows)
        self._stream = pyte.Stream(self.screen)
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def write(self, value):
        os.write(self._master, value)

    def read_until(self, expected, *, occurrences=1):
        deadline = time.monotonic() + 5
        while self.output.count(expected) < occurrences:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise TimeoutError(bytes(self.output))
            readable, _, _ = select.select([self._master], [], [], timeout)
            if not readable:
                raise TimeoutError(bytes(self.output))
            self._read()

    def resize(self, rows, columns):
        self._rows = rows
        self._columns = columns
        self.screen.resize(lines=rows, columns=columns)
        self._set_window_size(self._master, rows, columns)

    def settle(self):
        while True:
            readable, _, _ = select.select([self._master], [], [], 0.05)
            if not readable:
                return
            self._read()

    def read_until_screen(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate():
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise TimeoutError(bytes(self.output))
            readable, _, _ = select.select([self._master], [], [], timeout)
            if not readable:
                raise TimeoutError(bytes(self.output))
            self._read()

    def wait(self):
        return_code = self.process.wait(timeout=5)
        self.read_remaining()
        return return_code

    def read_remaining(self):
        while True:
            try:
                self._read()
            except OSError as error:
                if error.errno == 5:
                    return
                raise

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            self.process.wait(timeout=5)
        os.close(self._master)

    def visible_lines(self):
        return [line.rstrip() for line in self.screen.display]

    def row_containing(self, text):
        matches = [
            row for row, line in enumerate(self.visible_lines()) if text in line
        ]
        if len(matches) != 1:
            message = f"expected one row containing {text!r}: {matches}"
            raise AssertionError(message)
        return matches[0]

    def backgrounds(self, row, start, end):
        return [
            self.screen.buffer[row][column].bg for column in range(start, end)
        ]

    def foregrounds(self, row, start, end):
        return [
            self.screen.buffer[row][column].fg for column in range(start, end)
        ]

    def dark_blank_rows(self):
        rows = []
        for row, line in enumerate(self.visible_lines()):
            if line:
                continue
            if (
                self.backgrounds(row, 0, self._columns)
                == [ENTRY_BACKGROUND_COLOR] * self._columns
            ):
                rows.append(row)
        return rows

    def snapshot(self):
        cells = tuple(
            tuple(
                (
                    self.screen.buffer[row][column].data,
                    self.screen.buffer[row][column].fg,
                    self.screen.buffer[row][column].bg,
                )
                for column in range(self._columns)
            )
            for row in range(self._rows)
        )
        return cells, self.screen.cursor.x, self.screen.cursor.y

    def _read(self):
        chunk = os.read(self._master, 65536)
        self.output.extend(chunk)
        self._stream.feed(self._decoder.decode(chunk))

    @staticmethod
    def _set_window_size(descriptor, rows, columns):
        size = struct.pack("HHHH", rows, columns, 0, 0)
        fcntl.ioctl(descriptor, termios.TIOCSWINSZ, size)


def _assert_frame(terminal, lines, *, dark_rows, cursor):
    terminal.settle()
    expected_lines = [*lines, *([""] * (terminal._rows - len(lines)))]
    assert terminal.visible_lines() == expected_lines
    for row in range(terminal._rows):
        expected_background = (
            ENTRY_BACKGROUND_COLOR if row in dark_rows else "default"
        )
        assert (
            terminal.backgrounds(row, 0, terminal._columns)
            == [expected_background] * terminal._columns
        )
    assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == cursor


def _read_event(descriptor, expected):
    readable, _, _ = select.select([descriptor], [], [], 5)
    if not readable:
        raise TimeoutError(expected)
    assert os.read(descriptor, len(expected)) == expected


def _screen_from_output(output, *, rows, columns):
    screen = pyte.Screen(columns, rows)
    pyte.Stream(screen).feed(output.decode(errors="replace"))
    return screen


@pytest.mark.parametrize(
    "keys", [b"\x1b[200~first\nsecond\x1b[201~\r", b"first\x1b[13;2usecond\r"]
)
def test_multiline_input_remains_one_editable_buffer(keys):
    return_code, output = _run_editor(keys)

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='first\\nsecond'" in output
    assert b"\x1b[?1049h" not in output


def test_plain_return_uses_inline_curses_editor():
    return_code, output = _run_editor(b"single line\r")

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='single line'" in output
    assert b"\x1b[?1049h" not in output
    editing_ended = output.index(b"\x1b[?2004l\x1b[<u")
    accepted_input = output.rfind(b"single line", 0, editing_ended)
    ordinary_output = output.index(b"RESULT='single line'")
    assert accepted_input < editing_ended < ordinary_output


def test_multiline_area_reapplies_background_after_newline():
    return_code, output = _run_editor(b"first\nsecond\r")

    assert return_code == 0, output.decode(errors="replace")
    colored_rows = (
        ENTRY_BACKGROUND
        + ERASE_TO_LINE_END
        + ENTRY_BACKGROUND
        + b"first\x1b[0m\r\n"
        + ENTRY_BACKGROUND
        + ERASE_TO_LINE_END
        + ENTRY_BACKGROUND
        + b"second\x1b[0m"
    )
    assert colored_rows in output


def test_repaint_hides_cursor_until_it_reaches_the_input_position():
    return_code, output = _run_editor(b"text\r")

    assert return_code == 0, output.decode(errors="replace")
    assert b"\x1b[?25l" in output
    assert b"\x1b[?25h" in output


def test_control_c_clears_input_without_leaving_editor():
    return_code, output = _run_editor(b"discard\x03kept\r")

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='kept'" in output
    assert b"KeyboardInterrupt" not in output


def test_control_z_suspends_and_preserves_the_draft():
    events = []

    class Renderer:
        def suspend(self):
            events.append("renderer-suspend")

        def resume(self):
            events.append("renderer-resume")

    class TerminalInput:
        def suspend(self):
            events.append("process-suspend")

    editor = TerminalEditor(
        "",
        Renderer(),
        defer_submission=False,
        stop=None,
        terminal_input=TerminalInput(),
    )
    editor._characters = list("draft")
    editor._cursor = len(editor._characters)

    assert editor._handle_key(CTRL_Z, editor._terminal_input) is None
    assert events == [
        "renderer-suspend",
        "process-suspend",
        "renderer-resume",
    ]
    assert "".join(editor._characters) == "draft"


def test_raw_terminal_suspend_restores_settings_around_stop(monkeypatch):
    previous_settings = [1, 2, 3, 4, 5, 6, [7]]
    events = []
    terminal_input = RawTerminalInput(12)
    terminal_input._previous_settings = previous_settings

    monkeypatch.setattr(
        termios,
        "tcsetattr",
        lambda descriptor, when, settings: events.append(
            ("restore", descriptor, when, settings)
        ),
    )
    monkeypatch.setattr(
        os, "kill", lambda process, sig: events.append(("stop", process, sig))
    )
    monkeypatch.setattr(
        "clive.terminal.input.tty.setraw",
        lambda descriptor: events.append(("raw", descriptor)),
    )

    terminal_input.suspend()

    assert events == [
        ("restore", 12, termios.TCSADRAIN, previous_settings),
        ("stop", 0, signal.SIGTSTP),
        ("raw", 12),
    ]


def test_csi_u_control_sequence_is_handled_instead_of_inserted():
    return_code, output = _run_editor(b"abc\x1b[97;5uX\r")

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='Xabc'" in output
    assert b"97;5u" not in output


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        (b"abc\x02X\r", "abXc"),
        (b"one two\x1bbX\r", "one Xtwo"),
        (b"one two\x17\r", "one "),
        (b"one two\x17\x19\r", "one two"),
        (b"one two\x1bb\x1bd\r", "one "),
        (b"abc\x14\r", "acb"),
        (b"ONE two\x01\x1bl\x1bu\r", "one TWO"),
        (b"one two\x1b[98;3uX\r", "one Xtwo"),
        (b"one two\x1b[27;3;98~X\r", "one Xtwo"),
    ],
)
def test_readline_editing_shortcuts(keys, expected):
    return_code, output = _run_editor(keys)

    assert return_code == 0, output.decode(errors="replace")
    assert f"RESULT={expected!r}".encode() in output


def test_control_r_incrementally_searches_history():
    return_code, output = _run_editor(
        b"\x12beta\r", history=("alpha", "first beta", "new beta")
    )

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='new beta'" in output


@pytest.mark.parametrize(
    ("keys", "expected", "colored_match"),
    [
        (b"\x12beta", "(reverse-search) beta: new beta", "new beta"),
        (b"\x12missing", "(reverse-search) missing: [no match]", None),
    ],
)
def test_control_r_displays_query_and_result(keys, expected, colored_match):
    _assert_reverse_search_display(
        keys,
        expected,
        history=("alpha", "new beta"),
        colored_match=colored_match,
    )


def test_control_r_submits_query_when_it_has_no_match():
    return_code, output = _run_editor(
        b"\x12missing\r", history=("alpha", "beta")
    )

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='missing'" in output


def test_control_r_with_empty_query_selects_latest_history():
    return_code, output = _run_editor(
        b"\x12\r", history=("alpha", "latest")
    )

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='latest'" in output


def test_repeated_control_r_selects_an_older_match():
    return_code, output = _run_editor(
        b"\x12beta\x12\r", history=("alpha", "first beta", "new beta")
    )

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='first beta'" in output


def test_repeated_control_r_keeps_oldest_match_when_search_is_exhausted():
    return_code, output = _run_editor(
        b"\x12beta\x12\x12\r",
        history=("alpha", "first beta", "new beta"),
    )

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='first beta'" in output


def test_control_r_backspace_broadens_search_from_latest_history():
    return_code, output = _run_editor(
        b"\x12betaz\x7f\r",
        history=("first beta", "new beta"),
    )

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='new beta'" in output


def test_editing_key_accepts_control_r_match_before_editing():
    return_code, output = _run_editor(
        b"\x12beta\x1b[DX\r", history=("new beta",)
    )

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='new betXa'" in output


def test_existing_input_seeds_control_r_search():
    return_code, output = _run_editor(
        b"needle\x12\r", history=("old needle", "other", "new needle")
    )

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='new needle'" in output


@pytest.mark.parametrize("newline", [b"\n", b"\x1b\r"])
def test_legacy_terminal_newline_fallbacks(newline):
    return_code, output = _run_editor(b"first" + newline + b"second\r")

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='first\\nsecond'" in output


def test_renderer_output_erases_and_redraws_active_editor():
    return_code, output = _run_editor_with_output(b"draft")

    assert return_code == 0, output.decode(errors="replace")
    # Write coalescing is opportunistic, so the two writes reach the
    # terminal as one batch or two; only their order is guaranteed.
    output_start = output.index(b"FIRST")
    after_output = output[output_start:]
    redraw = ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"draft"
    assert redraw in after_output
    assert after_output.index(b"FIRST") < after_output.index(b"SECOND")
    assert b"RESULT='draft done'" in output


def test_renderer_flush_does_not_redraw_stale_editor_text():
    return_code, output = _run_editor_with_output(b"current")

    assert return_code == 0, output.decode(errors="replace")
    after_output = output[output.index(b"FIRST") :]
    final_redraw = (
        ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"current"
    )
    assert final_redraw in after_output
    stale_redraw = (
        ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"curr\x1b[0m"
    )
    assert stale_redraw not in after_output


def test_session_accepts_queued_input_while_response_streams():
    read_descriptor, write_descriptor = os.pipe()
    program = _streaming_session_program(read_descriptor)
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-c", program],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
        pass_fds=(read_descriptor,),
    )
    os.close(slave)
    os.close(read_descriptor)
    colored_second_input = (
        ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"two"
    )
    try:
        output = _read_until(master, EDITING_STARTED)
        os.write(master, b"one\r")
        output += _read_until(master, b"FIRST")
        os.write(master, b"two\r")
        output += _read_until(master, colored_second_input)
        os.write(write_descriptor, b"1")
        os.close(write_descriptor)
        output += _read_until(master, b"THIRD")
        os.write(master, b"/exit\r")
        return_code = process.wait(timeout=5)
        output += _read_remaining(master)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        with suppress(OSError):
            os.close(write_descriptor)
        os.close(master)

    assert return_code == 0, output.decode(errors="replace")
    assert b"REQUESTS=2" in output
    second_response = output.index(b"SECOND")
    committed_second_input = output.index(colored_second_input, second_response)
    third_response = output.index(b"THIRD", committed_second_input)
    assert second_response < committed_second_input < third_response


def test_active_text_and_unused_row_cells_have_entry_background():
    program = (
        "from clive.terminal.input import read_input\n"
        'read_input("\\x01\\x1b[48;2;24;24;24m\\x02")\n'
    )
    terminal = PtyProcess(program, rows=5, columns=20)
    colored_text = (
        ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"alpha beta"
    )
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"alpha beta")
        terminal.read_until(colored_text)
        terminal.settle()

        row = terminal.row_containing("alpha beta")
        assert terminal.backgrounds(row, 0, 20) == [ENTRY_BACKGROUND_COLOR] * 20
    finally:
        terminal.close()


def test_fresh_empty_prompt_has_entry_background_before_typing():
    terminal = PtyProcess(_command_session_program(), rows=4, columns=30)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.read_until(ENTRY_BACKGROUND)
        terminal.settle()

        assert terminal.visible_lines() == ["", "", "", ""]
        assert terminal.backgrounds(0, 0, 30) == [ENTRY_BACKGROUND_COLOR] * 30
        assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == (0, 0)
    finally:
        terminal.close()


def test_each_keypress_redraw_is_one_synchronized_visible_frame():
    program = (
        "from clive.terminal.input import read_input\n"
        'read_input("\\x01\\x1b[48;2;24;24;24m\\x02")\n'
    )
    terminal = PtyProcess(program, rows=4, columns=20)
    try:
        terminal.read_until(ENTRY_BACKGROUND)
        terminal.write(b"a")
        terminal.read_until(b"a\x1b[0m")
        terminal.settle()
        output_before_key = len(terminal.output)
        screen_before_key = terminal.snapshot()

        terminal.write(b"b")
        terminal.read_until(b"ab\x1b[0m")
        terminal.settle()
        transition = bytes(terminal.output[output_before_key:])

        assert transition.startswith(SYNCHRONIZED_OUTPUT_START)
        assert transition.endswith(SYNCHRONIZED_OUTPUT_END)
        assert screen_before_key[0][0][0][0] == "a"
        final_screen = _screen_from_output(
            bytes(terminal.output), rows=4, columns=20
        )
        assert final_screen.display[0].rstrip() == "ab"
        assert [final_screen.buffer[0][column].bg for column in range(20)] == [
            ENTRY_BACKGROUND_COLOR
        ] * 20
    finally:
        terminal.close()


def test_plain_return_starts_grey_prompt_on_next_terminal_line():
    release_read, release_write = os.pipe()
    started_read, started_write = os.pipe()
    terminal = PtyProcess(
        _blocked_response_session_program(release_read, started_write),
        rows=4,
        columns=30,
        pass_fds=(release_read, started_write),
    )
    os.close(release_read)
    os.close(started_write)
    colored_input = (
        ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"hello"
    )
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"hello")
        terminal.read_until(colored_input)
        terminal.settle()

        terminal.write(b"\r")
        readable, _, _ = select.select([started_read], [], [], 5)
        assert readable
        assert os.read(started_read, 1) == b"1"
        terminal.settle()

        assert terminal.visible_lines()[:2] == ["hello", ""]
        assert terminal.backgrounds(0, 0, 5) == [ENTRY_BACKGROUND_COLOR] * 5
        assert terminal.backgrounds(1, 0, 30) == [ENTRY_BACKGROUND_COLOR] * 30
        assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == (0, 1)
    finally:
        with suppress(OSError):
            os.write(release_write, b"1")
            os.close(release_write)
        os.close(started_read)
        terminal.close()


def test_repeated_empty_return_scrolls_unformatted_terminal_lines():
    terminal = PtyProcess(_command_session_program(), rows=4, columns=30)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.settle()
        newline_count = terminal.output.count(b"\r\n")
        terminal.write(b"\r\r\r")
        terminal.read_until(b"\r\n", occurrences=newline_count + 3)
        terminal.settle()

        assert terminal.visible_lines() == ["", "", "", ""]
        for row in range(3):
            assert terminal.backgrounds(row, 0, 30) == ["default"] * 30
        assert terminal.backgrounds(3, 0, 30) == [ENTRY_BACKGROUND_COLOR] * 30
        assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == (0, 3)
    finally:
        terminal.close()


def test_waiting_strip_covers_the_response_line_until_output_arrives():
    """The wait is shown where the answer will appear, then replaced."""
    release_read, release_write = os.pipe()
    started_read, started_write = os.pipe()
    terminal = PtyProcess(
        _waiting_session_program(release_read, started_write),
        rows=4,
        columns=30,
        pass_fds=(release_read, started_write),
    )
    os.close(release_read)
    os.close(started_write)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"hello\r")
        readable, _, _ = select.select([started_read], [], [], 5)
        assert readable
        assert os.read(started_read, 1) == b"1"

        # The strip paints the row below the submitted line, which is
        # where the response streams in.
        terminal.read_until_screen(
            lambda: any(
                background not in {"default", ENTRY_BACKGROUND_COLOR}
                for background in terminal.backgrounds(1, 0, 30)
            )
        )

        os.write(release_write, b"1")
        terminal.read_until(b"done")
        terminal.read_until_screen(
            lambda: "done" in terminal.visible_lines()[1]
        )
        assert all(
            background in {"default", ENTRY_BACKGROUND_COLOR}
            for background in terminal.backgrounds(1, 0, 30)
        )
    finally:
        with suppress(OSError):
            os.close(release_write)
        os.close(started_read)
        terminal.close()


def test_shift_return_stays_in_colored_multiline_editor_without_sending():
    release_read, release_write = os.pipe()
    started_read, started_write = os.pipe()
    terminal = PtyProcess(
        _blocked_response_session_program(release_read, started_write),
        rows=4,
        columns=30,
        pass_fds=(release_read, started_write),
    )
    os.close(release_read)
    os.close(started_write)
    colored_input = (
        ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"hello"
    )
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"hello")
        terminal.read_until(colored_input)
        terminal.write(b"\x1b[13;2uworld")
        terminal.read_until(b"world\x1b[0m")
        terminal.settle()

        readable, _, _ = select.select([started_read], [], [], 0.1)
        assert not readable
        assert terminal.visible_lines()[:2] == ["hello", "world"]
        for row in range(2):
            assert (
                terminal.backgrounds(row, 0, 30)
                == [ENTRY_BACKGROUND_COLOR] * 30
            )
        assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == (5, 1)
    finally:
        with suppress(OSError):
            os.write(release_write, b"1")
            os.close(release_write)
        os.close(started_read)
        terminal.close()


def test_streaming_style_resets_do_not_remove_editor_background():
    read_descriptor, write_descriptor = os.pipe()
    terminal = PtyProcess(
        _streaming_session_program(read_descriptor),
        rows=5,
        columns=30,
        pass_fds=(read_descriptor,),
    )
    os.close(read_descriptor)
    colored_second_input = (
        ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"two"
    )
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"one\r")
        terminal.read_until(b"FIRST")
        terminal.write(b"two")
        terminal.read_until(colored_second_input)
        redraw_count = terminal.output.count(colored_second_input)
        os.write(write_descriptor, b"1")
        os.close(write_descriptor)
        terminal.read_until(b"SECOND")
        terminal.read_until(colored_second_input, occurrences=redraw_count + 1)
        # The renderer can immediately erase an intermediate redraw while
        # processing the remaining streamed output, then draw the editor in
        # its final position. Assert only after that output batch settles.
        terminal.settle()

        row = terminal.row_containing("two")
        assert terminal.backgrounds(row, 0, 30) == [ENTRY_BACKGROUND_COLOR] * 30
    finally:
        with suppress(OSError):
            os.close(write_descriptor)
        terminal.close()


def test_submission_racing_response_preserves_screen_order_and_columns():
    read_descriptor, write_descriptor = os.pipe()
    terminal = PtyProcess(
        _streaming_session_program(read_descriptor),
        rows=8,
        columns=40,
        pass_fds=(read_descriptor,),
    )
    os.close(read_descriptor)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"one\r")
        terminal.read_until(b"FIRST")
        terminal.write(b"two\r")
        os.write(write_descriptor, b"1")
        os.close(write_descriptor)
        terminal.read_until(b"THIRD")
        terminal.settle()

        lines = terminal.visible_lines()
        assert [line for line in lines if line] == [
            "one",
            "FIRST SECOND",
            "two",
            "THIRD",
        ]
        second_input_row = terminal.row_containing("two")
        assert (
            terminal.backgrounds(second_input_row, 0, 3)
            == [ENTRY_BACKGROUND_COLOR] * 3
        )
    finally:
        with suppress(OSError):
            os.close(write_descriptor)
        terminal.close()


def test_multiple_prompts_queued_during_response_preserve_turn_order():
    read_descriptor, write_descriptor = os.pipe()
    terminal = PtyProcess(
        _streaming_session_program(read_descriptor),
        rows=10,
        columns=40,
        pass_fds=(read_descriptor,),
    )
    os.close(read_descriptor)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"one\r")
        terminal.read_until(b"FIRST")
        terminal.write(b"two\rthree\r")
        os.write(write_descriptor, b"1")
        os.close(write_descriptor)
        terminal.read_until(b"THIRD", occurrences=2)
        terminal.settle()

        assert [line for line in terminal.visible_lines() if line] == [
            "one",
            "FIRST SECOND",
            "two",
            "THIRD",
            "three",
            "THIRD",
        ]
    finally:
        with suppress(OSError):
            os.close(write_descriptor)
        terminal.close()


def test_burst_text_and_empty_returns_preserve_lines_and_request_count():
    read_descriptor, write_descriptor = os.pipe()
    terminal = PtyProcess(
        _streaming_session_program(read_descriptor),
        rows=10,
        columns=40,
        pass_fds=(read_descriptor,),
    )
    os.close(read_descriptor)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"one\r")
        terminal.read_until(b"FIRST")
        terminal.write(b"\rtwo\r")
        os.write(write_descriptor, b"1")
        os.close(write_descriptor)
        terminal.read_until(b"THIRD")
        terminal.settle()

        lines = terminal.visible_lines()
        assert lines[:6] == ["one", "FIRST SECOND", "", "two", "THIRD", ""]
    finally:
        with suppress(OSError):
            os.close(write_descriptor)
        terminal.close()


def test_character_stream_preserves_multiline_editor_after_every_delta():
    read_descriptor, write_descriptor = os.pipe()
    terminal = PtyProcess(
        _character_stream_session_program(read_descriptor),
        rows=8,
        columns=30,
        pass_fds=(read_descriptor,),
    )
    os.close(read_descriptor)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"go\r")
        for character in b"ABC":
            os.write(write_descriptor, b"1")
            terminal.read_until(bytes([character]))
        terminal.write(b"left\x1b[13;2uright")
        terminal.read_until(b"right\x1b[0m")
        terminal.settle()

        for index, character in enumerate(b"DEFGHIJ", start=4):
            os.write(write_descriptor, b"1")
            terminal.read_until(bytes([character]))
            terminal.settle()
            lines = [line for line in terminal.visible_lines() if line]
            assert lines == ["go", "ABCDEFGHIJ"[:index], "left", "right"]
            for text in ("left", "right"):
                row = terminal.row_containing(text)
                assert (
                    terminal.backgrounds(row, 0, 30)
                    == [ENTRY_BACKGROUND_COLOR] * 30
                )
    finally:
        with suppress(OSError):
            os.close(write_descriptor)
        terminal.close()


@pytest.mark.parametrize("key", INTERRUPT_KEY_BYTES)
def test_abandoning_right_after_submitting_is_not_missed(key):
    """The gap before the worker starts still counts as a request."""
    read_descriptor, write_descriptor = os.pipe()
    terminal = PtyProcess(
        _character_stream_session_program(read_descriptor),
        rows=6,
        columns=30,
        pass_fds=(read_descriptor,),
    )
    os.close(read_descriptor)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"go\r" + key)
        # Nothing has streamed yet, so waking the stream once is enough
        # for it to see the interrupt before showing anything.
        for _ in range(4):
            if "interrupted" in terminal.visible_lines():
                break
            with suppress(OSError):
                os.write(write_descriptor, b"1")
            terminal.settle()

        shown = [line for line in terminal.visible_lines() if line]
        assert "interrupted" in shown
        assert not any(line.startswith("AB") for line in shown)
    finally:
        with suppress(OSError):
            os.close(write_descriptor)
        terminal.close()


@pytest.mark.parametrize("key", INTERRUPT_KEY_BYTES)
def test_abandoning_a_response_stops_it_and_keeps_the_draft(key):
    read_descriptor, write_descriptor = os.pipe()
    terminal = PtyProcess(
        _character_stream_session_program(read_descriptor),
        rows=6,
        columns=30,
        pass_fds=(read_descriptor,),
    )
    os.close(read_descriptor)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"go\r")
        os.write(write_descriptor, b"111")
        terminal.read_until_screen(
            lambda: any(
                line.startswith("ABC") for line in terminal.visible_lines()
            )
        )
        terminal.write(b"keep")
        terminal.read_until_screen(lambda: "keep" in terminal.visible_lines())

        terminal.write(key)
        # The stream blocks between characters, so it only notices the
        # interrupt once another character wakes it. Six releases leave
        # the tenth unsent, so the response cannot finish on its own.
        for _ in range(6):
            if "interrupted" in terminal.visible_lines():
                break
            with suppress(OSError):
                os.write(write_descriptor, b"1")
            terminal.settle()

        shown = [line for line in terminal.visible_lines() if line]
        assert "interrupted" in shown
        # What arrived before the keypress stays; the rest never runs.
        assert any(line.startswith("ABC") for line in shown)
        assert not any("ABCDEFGHIJ" in line for line in shown)
        assert "keep" in shown
    finally:
        with suppress(OSError):
            os.close(write_descriptor)
        terminal.close()


def test_restart_redraws_the_journal_with_current_rendering():
    terminal = PtyProcess(
        _restart_command_session_program(), rows=4, columns=30
    )
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.settle()
        assert "recent journal" not in terminal.visible_lines()

        terminal.write(b"/restart\r")
        terminal.read_until(EDITING_STARTED, occurrences=2)
        terminal.settle()

        assert "recent journal" in terminal.visible_lines()
        assert "/restart" not in terminal.visible_lines()

        terminal.write(b"/exit\r")
        assert terminal.wait() == 0
    finally:
        terminal.close()


def test_streaming_jsonl_table_rerenders_in_place():
    read_descriptor, write_descriptor = os.pipe()
    terminal = PtyProcess(
        _table_stream_session_program(read_descriptor),
        rows=10,
        columns=50,
        pass_fds=(read_descriptor,),
    )
    os.close(read_descriptor)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"show\r")

        os.write(write_descriptor, b"1")
        terminal.read_until_screen(
            lambda: any("alpha" in line for line in terminal.visible_lines())
        )
        assert not any("beta" in line for line in terminal.visible_lines())

        os.write(write_descriptor, b"1")
        terminal.read_until_screen(
            lambda: any("beta" in line for line in terminal.visible_lines())
        )
        terminal.settle()
        visible = "\n".join(terminal.visible_lines())
        assert visible.count("Name") == 1
        assert visible.count("alpha") == 1
        assert visible.count("beta") == 1
        table_lines = [
            line
            for line in terminal.visible_lines()
            if "+" in line or "|" in line
        ]
        assert all(line.startswith(("+", "|")) for line in table_lines)

        os.write(write_descriptor, b"1")
        terminal.settle()
        terminal.write(b"/exit\r")
        assert terminal.wait() == 0
    finally:
        with suppress(OSError):
            os.close(write_descriptor)
        terminal.close()


def test_bracketed_multiline_paste_is_colored_then_submits_once():
    read_descriptor, write_descriptor = os.pipe()
    terminal = PtyProcess(
        _streaming_session_program(read_descriptor),
        rows=6,
        columns=30,
        pass_fds=(read_descriptor,),
    )
    os.close(read_descriptor)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"\x1b[200~alpha\nbeta\x1b[201~")
        terminal.read_until(b"beta\x1b[0m")
        terminal.settle()

        assert terminal.visible_lines()[:2] == ["alpha", "beta"]
        for row in range(2):
            assert (
                terminal.backgrounds(row, 0, 30)
                == [ENTRY_BACKGROUND_COLOR] * 30
            )

        terminal.write(b"\r")
        terminal.read_until(b"FIRST")
        terminal.settle()
        assert terminal.visible_lines()[:3] == ["alpha", "beta", "FIRST"]
    finally:
        with suppress(OSError):
            os.write(write_descriptor, b"1")
            os.close(write_descriptor)
        terminal.close()


def test_unicode_width_and_combining_mark_place_cursor_correctly():
    program = (
        "from clive.terminal.input import read_input\n"
        'read_input("\\x01\\x1b[48;2;24;24;24m\\x02")\n'
    )
    terminal = PtyProcess(program, rows=4, columns=10)
    text = "a界e\u0301"
    encoded = text.encode()
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(encoded)
        terminal.read_until(encoded)
        terminal.settle()

        rendered = terminal.visible_lines()[0]
        assert unicodedata.normalize("NFC", rendered).startswith(
            unicodedata.normalize("NFC", text)
        )
        assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == (4, 0)
        assert terminal.backgrounds(0, 0, 10) == [ENTRY_BACKGROUND_COLOR] * 10
    finally:
        terminal.close()


def test_history_recall_repaints_unformatted_line_as_editor():
    terminal = PtyProcess(_command_session_program(), rows=8, columns=40)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"/help\r")
        terminal.read_until(b"/exit    leave Clive")
        terminal.settle()
        terminal.write(b"\x1b[A")
        recalled = (
            ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"/help"
        )
        terminal.read_until(recalled)
        terminal.settle()

        row = terminal.row_containing("/help")
        assert terminal.backgrounds(row, 0, 40) == [ENTRY_BACKGROUND_COLOR] * 40
        assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == (5, row)
    finally:
        terminal.close()


def test_resize_during_character_stream_preserves_response_and_draft():
    read_descriptor, write_descriptor = os.pipe()
    terminal = PtyProcess(
        _character_stream_session_program(read_descriptor),
        rows=8,
        columns=20,
        pass_fds=(read_descriptor,),
    )
    os.close(read_descriptor)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"go\r")
        os.write(write_descriptor, b"11")
        terminal.read_until(b"B")
        terminal.write(b"long-draft-text")
        terminal.read_until(b"long-draft-text")
        terminal.resize(8, 10)
        os.write(write_descriptor, b"11111111")
        terminal.read_until_screen(
            lambda: "ABCDEFGHIJ" in "".join(terminal.visible_lines())
        )
        terminal.settle()

        visible_text = "\n".join(terminal.visible_lines())
        assert "ABCDEFGHIJ" in visible_text.replace("\n", "")
        assert "long-draft-text" in visible_text.replace("\n", "")
    finally:
        with suppress(OSError):
            os.close(write_descriptor)
        terminal.close()


def test_carriage_return_shell_output_overwrites_without_cursor_drift():
    terminal = PtyProcess(_command_session_program(), rows=8, columns=40)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"!printf 'step1\\rstep2\\nfinal\\n'\r")
        terminal.read_until(b"final")
        terminal.settle()

        lines = [line for line in terminal.visible_lines() if line]
        assert "step2" in lines
        assert "final" in lines
        assert all(line == line.lstrip() for line in lines)
    finally:
        terminal.close()


def test_startup_header_lines_begin_at_column_zero_in_raw_mode():
    terminal = PtyProcess(
        _command_session_program(quiet=False), rows=10, columns=80
    )
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.settle()

        lines = [line for line in terminal.visible_lines() if line]
        assert lines[0] == "CLIVE / 0.1.0"
        assert lines[1] == "  model    test / test"
        assert lines[2] == "  auth     signed in"
        assert lines[3].startswith("  session  /")
    finally:
        terminal.close()


def test_complete_two_turn_interaction_matches_every_rendered_frame():
    release_read, release_write = os.pipe()
    events_read, events_write = os.pipe()
    terminal = PtyProcess(
        _frame_controlled_session_program(release_read, events_write),
        rows=10,
        columns=20,
        pass_fds=(release_read, events_write),
    )
    os.close(release_read)
    os.close(events_write)
    try:
        terminal.read_until(EDITING_STARTED)
        _assert_frame(terminal, [], dark_rows={0}, cursor=(0, 0))

        terminal.write(b"h")
        terminal.read_until(b"h\x1b[0m")
        _assert_frame(terminal, ["h"], dark_rows={0}, cursor=(1, 0))

        terminal.write(b"i")
        terminal.read_until(b"hi\x1b[0m")
        _assert_frame(terminal, ["hi"], dark_rows={0}, cursor=(2, 0))

        terminal.write(b"\x1b[13;2u")
        terminal.read_until(b"hi\x1b[0m\r\n")
        _assert_frame(terminal, ["hi", ""], dark_rows={0, 1}, cursor=(0, 1))

        terminal.write(b"there")
        terminal.read_until(b"there\x1b[0m")
        _assert_frame(
            terminal, ["hi", "there"], dark_rows={0, 1}, cursor=(5, 1)
        )

        terminal.write(b"\r")
        _read_event(events_read, b"S1")
        _assert_frame(
            terminal, ["hi", "there", ""], dark_rows={0, 1, 2}, cursor=(0, 2)
        )

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: terminal.visible_lines()[2] == "A")
        _assert_frame(
            terminal,
            ["hi", "there", "A", ""],
            dark_rows={0, 1, 3},
            cursor=(0, 3),
        )

        terminal.write(b"next")
        terminal.read_until(b"next\x1b[0m")
        _assert_frame(
            terminal,
            ["hi", "there", "A", "next"],
            dark_rows={0, 1, 3},
            cursor=(4, 3),
        )

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: terminal.visible_lines()[2] == "AB")
        _assert_frame(
            terminal,
            ["hi", "there", "AB", "next"],
            dark_rows={0, 1, 3},
            cursor=(4, 3),
        )

        terminal.write(b"\r")
        terminal.read_until_screen(lambda: terminal.screen.cursor.y == 4)
        _assert_frame(
            terminal,
            ["hi", "there", "AB", "next", ""],
            dark_rows={0, 1, 3, 4},
            cursor=(0, 4),
        )

        os.write(release_write, b"1")
        _read_event(events_read, b"S2")
        terminal.read_until_screen(lambda: terminal.visible_lines()[2] == "ABC")
        _assert_frame(
            terminal,
            ["hi", "there", "ABC", "next", ""],
            dark_rows={0, 1, 3, 4},
            cursor=(0, 4),
        )

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: terminal.visible_lines()[4] == "D")
        _assert_frame(
            terminal,
            ["hi", "there", "ABC", "next", "D", ""],
            dark_rows={0, 1, 3, 5},
            cursor=(0, 5),
        )

        terminal.write(b"draft")
        terminal.read_until(b"draft\x1b[0m")
        _assert_frame(
            terminal,
            ["hi", "there", "ABC", "next", "D", "draft"],
            dark_rows={0, 1, 3, 5},
            cursor=(5, 5),
        )

        # Backspaces rather than Ctrl-C: while a response streams, Ctrl-C
        # abandons it instead of clearing the draft.
        terminal.write(b"\x7f" * 5)
        terminal.read_until_screen(
            lambda: "draft" not in terminal.visible_lines()
        )
        _assert_frame(
            terminal,
            ["hi", "there", "ABC", "next", "D", ""],
            dark_rows={0, 1, 3, 5},
            cursor=(0, 5),
        )

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: terminal.visible_lines()[4] == "DE")
        _assert_frame(
            terminal,
            ["hi", "there", "ABC", "next", "DE", ""],
            dark_rows={0, 1, 3, 5},
            cursor=(0, 5),
        )
    finally:
        with suppress(OSError):
            os.close(release_write)
        os.close(events_read)
        terminal.close()


def test_two_turn_interaction_matches_frames_at_terminal_bottom_edge():
    release_read, release_write = os.pipe()
    events_read, events_write = os.pipe()
    terminal = PtyProcess(
        _frame_controlled_session_program(release_read, events_write),
        rows=4,
        columns=12,
        pass_fds=(release_read, events_write),
    )
    os.close(release_read)
    os.close(events_write)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"one\r")
        _read_event(events_read, b"S1")
        _assert_frame(terminal, ["one", ""], dark_rows={0, 1}, cursor=(0, 1))

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: terminal.visible_lines()[1] == "A")
        terminal.write(b"two\r")
        terminal.read_until_screen(lambda: terminal.screen.cursor.y == 3)
        _assert_frame(
            terminal,
            ["one", "A", "two", ""],
            dark_rows={0, 2, 3},
            cursor=(0, 3),
        )

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: terminal.visible_lines()[1] == "AB")
        _assert_frame(
            terminal,
            ["one", "AB", "two", ""],
            dark_rows={0, 2, 3},
            cursor=(0, 3),
        )

        os.write(release_write, b"1")
        _read_event(events_read, b"S2")
        terminal.read_until_screen(lambda: terminal.visible_lines()[1] == "ABC")
        _assert_frame(
            terminal,
            ["one", "ABC", "two", ""],
            dark_rows={0, 2, 3},
            cursor=(0, 3),
        )

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: "D" in terminal.visible_lines())
        _assert_frame(
            terminal, ["ABC", "two", "D", ""], dark_rows={1, 3}, cursor=(0, 3)
        )

        terminal.write(b"x")
        terminal.read_until(b"x\x1b[0m")
        _assert_frame(
            terminal, ["ABC", "two", "D", "x"], dark_rows={1, 3}, cursor=(1, 3)
        )

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: "DE" in terminal.visible_lines())
        _assert_frame(
            terminal, ["ABC", "two", "DE", "x"], dark_rows={1, 3}, cursor=(1, 3)
        )
    finally:
        with suppress(OSError):
            os.close(release_write)
        os.close(events_read)
        terminal.close()


@pytest.mark.parametrize("output_length", [9, 10, 11, 19, 20, 21])
def test_output_at_right_margin_preserves_every_character(output_length):
    read_descriptor, write_descriptor = os.pipe()
    output_text = "X" * output_length
    terminal = PtyProcess(
        _renderer_output_program(read_descriptor, output_text),
        rows=8,
        columns=10,
        pass_fds=(read_descriptor,),
    )
    os.close(read_descriptor)
    colored_draft = (
        ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"draft"
    )
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"draft")
        terminal.read_until(colored_draft)
        os.write(write_descriptor, b"1")
        os.close(write_descriptor)
        terminal.read_until_screen(
            lambda: output_text in "".join(terminal.visible_lines())
        )
        terminal.settle()

        visible = "".join(terminal.visible_lines())
        assert output_text in visible
        assert "draft" in visible
    finally:
        with suppress(OSError):
            os.close(write_descriptor)
        terminal.close()


def test_ansi_colored_shell_output_keeps_following_lines_aligned():
    terminal = PtyProcess(_command_session_program(), rows=8, columns=40)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"!printf '\\033[31mred\\033[0m\\nplain\\n'\r")
        terminal.read_until(b"plain")
        terminal.settle()

        lines = [line for line in terminal.visible_lines() if line]
        assert "red" in lines
        assert "plain" in lines
        assert all(line == line.lstrip() for line in lines)
        red_row = terminal.visible_lines().index("red")
        assert [
            terminal.screen.buffer[red_row][column].fg for column in range(3)
        ] == ["red"] * 3
    finally:
        terminal.close()


def test_streamed_model_output_keeps_xml_color_while_editor_is_active():
    terminal = PtyProcess(
        _colored_response_session_program(), rows=8, columns=40
    )
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"question\r")
        terminal.read_until(b"COLOR")
        terminal.settle()

        row = terminal.row_containing("COLOR")
        start = terminal.visible_lines()[row].index("COLOR")
        assert [
            terminal.screen.buffer[row][column].fg
            for column in range(start, start + len("COLOR"))
        ] == ["123456"] * len("COLOR")

        terminal.write(b"/exit\r")
        assert terminal.wait() == 0
    finally:
        terminal.close()


def test_long_shell_output_scrolls_without_diagonal_indentation():
    terminal = PtyProcess(_command_session_program(), rows=8, columns=50)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"!seq 1 40\r")
        terminal.read_until(b"Command output written")
        terminal.settle()

        lines = [line for line in terminal.visible_lines() if line]
        numeric_lines = [line for line in lines if line.isdecimal()]
        assert numeric_lines
        assert numeric_lines[-1] == "40"
        assert all(line == line.lstrip() for line in lines)
    finally:
        terminal.close()


def test_draft_remains_editable_during_long_shell_output():
    terminal = PtyProcess(_command_session_program(), rows=8, columns=50)
    command = (
        b"!i=1; while [ $i -le 40 ]; do echo ROW-$i; "
        b"i=$((i+1)); sleep 0.01; done\r"
    )
    colored_draft = (
        ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"draft"
    )
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(command)
        terminal.read_until(b"ROW-5")
        terminal.write(b"draft")
        terminal.read_until(colored_draft)
        terminal.read_until(b"ROW-40")
        redraw_count = terminal.output.count(colored_draft)
        terminal.read_until(colored_draft, occurrences=redraw_count + 1)
        terminal.settle()

        row = terminal.row_containing("draft")
        assert terminal.backgrounds(row, 0, 50) == [ENTRY_BACKGROUND_COLOR] * 50
        output_lines = [
            line for line in terminal.visible_lines() if line.startswith("ROW-")
        ]
        assert output_lines
        assert all(line == line.lstrip() for line in output_lines)
        assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == (5, row)
    finally:
        terminal.close()


def test_control_c_interrupts_local_shell_command_and_keeps_draft():
    terminal = PtyProcess(_command_session_program(), rows=8, columns=50)
    command = b"!printf 'START\\n'; sleep 30; printf 'END\\n'\r"
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(command)
        terminal.read_until(b"START")
        terminal.write(b"draft")
        terminal.read_until(b"draft\x1b[0m")

        terminal.write(b"\x03")
        terminal.read_until(b"Command output written")
        terminal.settle()

        lines = terminal.visible_lines()
        assert "END" not in lines
        assert "draft" in lines
        terminal.write(b"\x15/exit\r")
        assert terminal.wait() == 0
    finally:
        terminal.close()


def test_control_d_exits_and_interrupts_local_shell_command():
    terminal = PtyProcess(_command_session_program(), rows=8, columns=50)
    command = b"!printf 'START\\n'; sleep 30; printf 'END\\n'\r"
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(command)
        terminal.read_until(b"START")

        terminal.write(b"\x04")
        assert terminal.wait() == 0

        lines = terminal.visible_lines()
        assert "END" not in lines
    finally:
        terminal.close()


def test_resize_reflows_editor_without_losing_text_or_background():
    program = (
        "from clive.terminal.input import read_input\n"
        'read_input("\\x01\\x1b[48;2;24;24;24m\\x02")\n'
    )
    terminal = PtyProcess(program, rows=6, columns=20)
    text = b"abcdefghijklmnopqr"
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(text)
        terminal.read_until(text)
        terminal.resize(6, 10)
        terminal.write(b"s")
        terminal.read_until(b"s\x1b[0m")
        terminal.settle()

        lines = [
            line.rstrip() for line in terminal.visible_lines() if line.rstrip()
        ]
        assert "".join(lines) == "abcdefghijklmnopqrs"
        for row, line in enumerate(terminal.visible_lines()):
            if not line.rstrip():
                continue
            assert (
                terminal.backgrounds(row, 0, 10)
                == [ENTRY_BACKGROUND_COLOR] * 10
            )
    finally:
        terminal.close()


def _run_editor(keys, *, history=()):
    program = (
        "from clive.session.history import restore_history\n"
        "from clive.terminal.input import read_input\n"
        f"restore_history({history!r})\n"
        'value = read_input("\\x01\\x1b[48;2;24;24;24m\\x02")\n'
        "print(f'RESULT={value!r}')\n"
    )
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-c", program],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
    )
    os.close(slave)
    try:
        output = _read_until(master, EDITING_STARTED)
        os.write(master, keys)
        return_code = process.wait(timeout=5)
        output += _read_remaining(master)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        os.close(master)
    return return_code, output


def _assert_reverse_search_display(
    keys, expected, *, history, colored_match=None
):
    program = (
        "from clive.session.history import restore_history\n"
        "from clive.terminal.input import read_input\n"
        f"restore_history({history!r})\n"
        'read_input("\\x01\\x1b[48;2;24;24;24m\\x02")\n'
    )
    terminal = PtyProcess(program)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(keys)
        terminal.read_until_screen(
            lambda: expected in "\n".join(terminal.visible_lines())
        )
        if colored_match is not None:
            row = terminal.row_containing(expected)
            line = terminal.visible_lines()[row]
            start = line.index(colored_match)
            end = start + len(colored_match)
            assert terminal.foregrounds(row, start, end) == [
                "56b6c2"
            ] * len(colored_match)
    finally:
        terminal.close()


def _streaming_session_program(release_descriptor):
    return f"""
import io
import tempfile
from pathlib import Path

from clive.session.loop import run_session as _run_session


class Auth:
    is_authenticated = True


class Model:
    auth = Auth()

    def __init__(self):
        self.inputs = []

    def stream_response(self, input_items, cancel=None):
        self.inputs.append(input_items)
        number = len(self.inputs)

        def stream():
            if number == 1:
                yield "<response>FIRST"
                import os
                os.read({release_descriptor}, 1)
                yield " SECOND</response>"
                text = "<response>FIRST SECOND</response>"
            else:
                yield "<response>THIRD</response>"
                text = "<response>THIRD</response>"
            return {{
                "output": [{{
                    "type": "message",
                    "role": "assistant",
                    "phase": "final",
                    "content": [{{"type": "output_text", "text": text}}],
                }}],
                "usage": {{
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "input_tokens_details": {{
                        "cached_tokens": 0,
                        "cache_write_tokens": 0,
                    }},
                }},
            }}

        return stream()


with tempfile.TemporaryDirectory() as directory:
    session_directory = Path(directory)
    model = Model()
    with (session_directory / "prefix.log").open("w+b") as prefix_log:
        _run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            io.StringIO(),
            model,
            session_directory,
            "test",
            "test",
            quiet=True,
            color=True,
            show_waiting=False,
        )
    print(f"REQUESTS={{len(model.inputs)}}")
"""


def _command_session_program(*, quiet=True):
    return f"""
import io
import tempfile
from pathlib import Path

from clive.session.loop import run_session as _run_session


class Auth:
    is_authenticated = True


class Model:
    auth = Auth()

    def stream_response(self, input_items, cancel=None):
        raise AssertionError("shell command must not call the model")


with tempfile.TemporaryDirectory() as directory:
    session_directory = Path(directory)
    with (session_directory / "prefix.log").open("w+b") as prefix_log:
        _run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            io.StringIO(),
            Model(),
            session_directory,
            "test",
            "test",
            quiet={quiet!r},
            color=True,
            show_waiting=False,
    )
"""


def _colored_response_session_program():
    return """
import io
import tempfile
from pathlib import Path

from clive.session.loop import run_session as _run_session


class Auth:
    is_authenticated = True


class Model:
    auth = Auth()

    def stream_response(self, input_items, cancel=None):
        text = '<response><span color="#123456">COLOR</span></response>'

        def stream():
            yield text
            return {
                "output": [{
                    "type": "message",
                    "role": "assistant",
                    "phase": "final",
                    "content": [{"type": "output_text", "text": text}],
                }],
                "usage": {
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "input_tokens_details": {
                        "cached_tokens": 0,
                        "cache_write_tokens": 0,
                    },
                },
            }

        return stream()


with tempfile.TemporaryDirectory() as directory:
    session_directory = Path(directory)
    with (session_directory / "prefix.log").open("w+b") as prefix_log:
        _run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            io.StringIO(),
            Model(),
            session_directory,
            "test",
            "test",
            quiet=True,
            color=True,
            show_waiting=False,
        )
"""


def _restart_command_session_program():
    return """
import io
import tempfile
from pathlib import Path

from clive.session.loop import run_session as _run_session
from clive.session.loop import RestartRequested


class Auth:
    is_authenticated = True


class Model:
    auth = Auth()

    def stream_response(self, input_items, cancel=None):
        raise AssertionError("restart must not call the model")


with tempfile.TemporaryDirectory() as directory:
    session_directory = Path(directory)
    prefix_path = session_directory / "prefix.log"
    prefix_path.write_text("<response>**recent journal**</response>\\n")
    for attempt in range(2):
        with prefix_path.open("a+b") as log:
            try:
                _run_session(
                    io.StringIO(),
                    log,
                    io.StringIO(),
                    io.StringIO(),
                    Model(),
                    session_directory,
                    "test",
                    "test",
                    quiet=True,
                    color=True,
                    show_waiting=False,
                    redraw_journal=attempt > 0,
                )
            except RestartRequested:
                continue
            break
"""


def _table_stream_session_program(release_descriptor):
    return f"""
import io
import os
import tempfile
from pathlib import Path

from clive.session.loop import run_session as _run_session


class Auth:
    is_authenticated = True


class Model:
    auth = Auth()

    def stream_response(self, input_items, cancel=None):
        def stream():
            text = "<response><table>\\n"
            yield text
            parts = [
                '{{"Name":"alpha","Count":2}}\\n',
                '{{"Name":"beta","Count":3}}\\n',
                "</table></response>",
            ]
            for part in parts:
                os.read({release_descriptor}, 1)
                text += part
                yield part
            return {{
                "output": [{{
                    "type": "message",
                    "role": "assistant",
                    "phase": "final",
                    "content": [{{"type": "output_text", "text": text}}],
                }}],
                "usage": {{
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "input_tokens_details": {{
                        "cached_tokens": 0,
                        "cache_write_tokens": 0,
                    }},
                }},
            }}
        return stream()


with tempfile.TemporaryDirectory() as directory:
    session_directory = Path(directory)
    with (session_directory / "prefix.log").open("w+b") as prefix_log:
        _run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            io.StringIO(),
            Model(),
            session_directory,
            "test",
            "test",
            quiet=True,
            color=True,
            show_waiting=False,
        )
"""


def _character_stream_session_program(release_descriptor):
    return f"""
import io
import os
import tempfile
from pathlib import Path

from clive.session.loop import run_session as _run_session


class Auth:
    is_authenticated = True


class Model:
    auth = Auth()

    def stream_response(self, input_items, cancel=None):
        def stream():
            yield "<response>"
            for character in "ABCDEFGHIJ":
                os.read({release_descriptor}, 1)
                yield character
            yield "</response>"
            text = "<response>ABCDEFGHIJ</response>"
            return {{
                "output": [{{
                    "type": "message",
                    "role": "assistant",
                    "phase": "final",
                    "content": [{{"type": "output_text", "text": text}}],
                }}],
                "usage": {{
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "input_tokens_details": {{
                        "cached_tokens": 0,
                        "cache_write_tokens": 0,
                    }},
                }},
            }}

        return stream()


with tempfile.TemporaryDirectory() as directory:
    session_directory = Path(directory)
    with (session_directory / "prefix.log").open("w+b") as prefix_log:
        _run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            io.StringIO(),
            Model(),
            session_directory,
            "test",
            "test",
            quiet=True,
            color=True,
            show_waiting=False,
        )
"""


def _frame_controlled_session_program(release_descriptor, events_descriptor):
    return f"""
import io
import os
import tempfile
from pathlib import Path

from clive.session.loop import run_session as _run_session


class Auth:
    is_authenticated = True


class Model:
    auth = Auth()

    def __init__(self):
        self.turn = 0

    def stream_response(self, input_items, cancel=None):
        self.turn += 1
        turn = self.turn
        response_text = "ABC" if turn == 1 else "DE"

        def stream():
            os.write({events_descriptor}, f"S{{turn}}".encode())
            yield "<response>"
            for character in response_text:
                os.read({release_descriptor}, 1)
                yield character
            yield "</response>"
            text = f"<response>{{response_text}}</response>"
            return {{
                "output": [{{
                    "type": "message",
                    "role": "assistant",
                    "phase": "final",
                    "content": [{{"type": "output_text", "text": text}}],
                }}],
                "usage": {{
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "input_tokens_details": {{
                        "cached_tokens": 0,
                        "cache_write_tokens": 0,
                    }},
                }},
            }}

        return stream()


with tempfile.TemporaryDirectory() as directory:
    session_directory = Path(directory)
    with (session_directory / "prefix.log").open("w+b") as prefix_log:
        _run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            io.StringIO(),
            Model(),
            session_directory,
            "test",
            "test",
            quiet=True,
            color=True,
            show_waiting=False,
        )
"""


def _renderer_output_program(release_descriptor, output_text):
    return f"""
import os
import threading

from clive.terminal.input import TerminalRenderer
from clive.terminal.input import read_input


renderer = TerminalRenderer()


def write_output():
    os.read({release_descriptor}, 1)
    renderer.write({output_text!r})
    renderer.write("\\x1b[0m")
    renderer.flush()


writer = threading.Thread(target=write_output)
writer.start()
prompt = "\\x01\\x1b[48;2;24;24;24m\\x02"
read_input(prompt, renderer=renderer)
writer.join()
renderer.close()
"""


def _waiting_session_program(release_descriptor, started_descriptor):
    """A session whose response is held back, with the strip enabled."""
    blocked = _blocked_response_session_program(
        release_descriptor, started_descriptor
    )
    return blocked.replace("show_waiting=False,", "show_waiting=True,")


def _blocked_response_session_program(release_descriptor, started_descriptor):
    return f"""
import io
import os
import tempfile
from pathlib import Path

from clive.app import load_config
from clive.session.loop import run_session as _run_session


class Auth:
    is_authenticated = True


class Model:
    auth = Auth()

    def stream_response(self, input_items, cancel=None):
        def stream():
            os.write({started_descriptor}, b"1")
            os.read({release_descriptor}, 1)
            text = "<response>done</response>"
            yield text
            return {{
                "output": [{{
                    "type": "message",
                    "role": "assistant",
                    "phase": "final",
                    "content": [{{"type": "output_text", "text": text}}],
                }}],
                "usage": {{
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "input_tokens_details": {{
                        "cached_tokens": 0,
                        "cache_write_tokens": 0,
                    }},
                }},
            }}

        return stream()


with tempfile.TemporaryDirectory() as directory:
    session_directory = Path(directory)
    config = load_config(None)
    with config as conf:
        waiting_config = conf.display.waiting
    with (session_directory / "prefix.log").open("w+b") as prefix_log:
        _run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            io.StringIO(),
            Model(),
            session_directory,
            "test",
            "test",
            quiet=True,
            color=True,
            show_waiting=False,
            waiting_config=waiting_config,
        )
"""


def _run_editor_with_output(initial_text):
    read_descriptor, write_descriptor = os.pipe()
    program = (
        "import os, sys, threading\n"
        "from clive.terminal.input import TerminalRenderer, read_input\n"
        "renderer = TerminalRenderer()\n"
        "def write_output():\n"
        "    os.read(int(sys.argv[1]), 1)\n"
        "    renderer.write('FIRST\\n')\n"
        "    renderer.write('SECOND\\n')\n"
        "    renderer.flush()\n"
        "writer = threading.Thread(target=write_output)\n"
        "writer.start()\n"
        "prompt = '\\x01\\x1b[48;2;24;24;24m\\x02'\n"
        "value = read_input(prompt, renderer=renderer)\n"
        "writer.join()\n"
        "renderer.close()\n"
        "print(f'RESULT={value!r}')\n"
    )
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-c", program, str(read_descriptor)],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
        pass_fds=(read_descriptor,),
    )
    os.close(slave)
    os.close(read_descriptor)
    try:
        output = _read_until(master, EDITING_STARTED)
        os.write(master, initial_text)
        output += _read_until(master, initial_text)
        os.write(write_descriptor, b"1")
        os.close(write_descriptor)
        output += _read_until(
            master,
            ENTRY_BACKGROUND
            + ERASE_TO_LINE_END
            + ENTRY_BACKGROUND
            + initial_text,
        )
        os.write(master, b" done\r")
        return_code = process.wait(timeout=5)
        output += _read_remaining(master)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        with suppress(OSError):
            os.close(write_descriptor)
        os.close(master)
    return return_code, output


def _read_until(descriptor, expected):
    output = b""
    deadline = time.monotonic() + 5
    while expected not in output:
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            raise TimeoutError(output)
        readable, _, _ = select.select([descriptor], [], [], timeout)
        if not readable:
            raise TimeoutError(output)
        output += os.read(descriptor, 4096)
    return output


def _read_remaining(descriptor):
    output = b""
    while True:
        try:
            output += os.read(descriptor, 4096)
        except OSError as error:
            if error.errno == 5:
                return output
            raise
