import codecs
import curses
import fcntl
import os
import pty
import select
import shlex
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unicodedata
from contextlib import contextmanager
from contextlib import suppress
from pathlib import Path

import pyte
import pytest

from clive.completion import default_engine
from clive.constants import CTRL_Z
from clive.constants import INTERRUPT_KEY_BYTES
from clive.constants import NORMAL_CURSOR_KEY_MODE
from clive.input_history import InputHistory
from clive.output_artifacts import write_output
from clive.terminal.input import _screen_position
from clive.terminal.input import _visual_lines
from clive.terminal.input import raw_terminal_input
from clive.terminal.input import RawTerminalInput
from clive.terminal.input import TerminalEditor
from clive.worker_thread import Shutdown
from tests.terminal.fixtures import renderer_for

ENTRY_BACKGROUND = b"\x1b[48;2;24;24;24m"
ERASE_TO_LINE_END = b"\x1b[K"
ENTRY_BACKGROUND_COLOR = "181818"
USER_BACKGROUND_COLOR = "183f48"
USER_BACKGROUND = b"\x1b[38;2;86;182;194;48;2;24;63;72m"
USER_FOREGROUND_COLOR = "56b6c2"
RESPONSE_FOREGROUND_COLOR = "a0a0a0"
EDITING_STARTED = b"\x1b[?2004h"
SYNCHRONIZED_OUTPUT_START = b"\x1b[?2026h"
SYNCHRONIZED_OUTPUT_END = b"\x1b[?2026l"
EDITOR_PROGRAM = """
from tests.terminal.fixtures import editing_terminal

with editing_terminal("\\x01\\x1b[48;2;24;24;24m\\x02", {history!r}) as pair:
    editor, renderer = pair
    submission = editor.read()
    renderer.commit_submission(submission)
print(f"RESULT={{submission.text!r}}")
"""
EDITOR_WITH_OUTPUT_PROGRAM = """
import os
import threading

from tests.terminal.fixtures import editing_terminal

def write_output():
    os.read({release_descriptor}, 1)
    renderer.write('FIRST\\n')
    renderer.write('SECOND\\n')
    renderer.flush()

with editing_terminal('\\x01\\x1b[48;2;24;24;24m\\x02') as (editor, renderer):
    writer = threading.Thread(target=write_output)
    writer.start()
    submission = editor.read()
    renderer.commit_submission(submission)
    writer.join(timeout=5)
    assert not writer.is_alive()
print(f'RESULT={{submission.text!r}}')
"""
REPLACING_JOURNAL_REPLAY_PROGRAM = """
from tests.terminal.fixtures import renderer_for
import sys
from clive.worker_thread import Shutdown


def replay(stream):
    assert stream.supports_replace_output
    stream.replace_output("", "draft row\\n")
    stream.replace_output("draft row\\n", "final row\\n")


shutdown = Shutdown()
renderer = renderer_for(sys.stdout, shutdown, 1, journal_replay=replay)
renderer.redraw_journal()
renderer.close()
shutdown.close()
print("REPLAY FINISHED", flush=True)
"""


def _quiet_program(program):
    """Keep Clive's diagnostics off the terminal under test.

    A session started through main() sends logging to clive.log. These
    programs start one directly, so with no handler configured Python's
    last resort writes WARNING and above to stderr, which here is the
    pty whose bytes the test reads. The renderer logs a stall whenever a
    dispatch exceeds a few milliseconds, which a loaded machine does
    routinely, and one such line mid-render shifts every row after it.
    """
    return (
        "import logging\n"
        "logging.getLogger('clive').addHandler(logging.NullHandler())\n"
    ) + program


class PtyProcess:
    def __init__(
        self, program, *, rows=24, columns=80, pass_fds=(), activity=False
    ):
        self.activity = activity
        self._rows = rows
        self._columns = columns
        self._master, slave = pty.openpty()
        try:
            self._set_window_size(slave, rows, columns)
            self.process = subprocess.Popen(
                [sys.executable, "-c", _quiet_program(program)],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                pass_fds=pass_fds,
            )
        except BaseException:
            os.close(self._master)
            raise
        finally:
            os.close(slave)
        self.output = bytearray()
        self.screen = pyte.Screen(columns, rows)
        self._stream = pyte.Stream(self.screen)
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def write(self, value):
        os.write(self._master, value)

    def read_until(self, expected, *, occurrences=1, after=0):
        self.read_until_screen(
            lambda: self.output.count(expected, after) >= occurrences
        )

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
        try:
            if self.process.poll() is None:
                self.process.terminate()
                self.process.wait(timeout=5)
        finally:
            os.close(self._master)

    def __enter__(self):
        return self

    def __exit__(self, *_exception):
        self.close()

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


def _assert_frame(terminal, lines, *, dark_rows, cursor, user_rows=()):
    assert not set(dark_rows).intersection(user_rows)
    expected_lines = [*lines, *([""] * (terminal._rows - len(lines)))]
    if terminal.activity:
        first_draft_row = min(dark_rows)
        for row in dark_rows:
            expected_lines[row] = ("  " + expected_lines[row]).rstrip()
        cursor = (cursor[0] + 2, cursor[1])
    expected_backgrounds = [
        [ENTRY_BACKGROUND_COLOR if row in dark_rows else "default"]
        * terminal._columns
        for row in range(terminal._rows)
    ]
    for row in user_rows:
        expected_backgrounds[row] = [USER_BACKGROUND_COLOR] * terminal._columns

    # Text can arrive before the renderer restores the cursor and background.
    # Wait for the complete expected frame, not an arbitrary quiet interval.
    def frame_matches():
        if terminal.activity:
            marker = terminal.visible_lines()[first_draft_row][:1]
            if not marker or marker not in "·|/-\\":
                return False
            expected_lines[first_draft_row] = (
                marker + expected_lines[first_draft_row][1:]
                if expected_lines[first_draft_row]
                else marker
            )
        return (
            terminal.output.endswith(SYNCHRONIZED_OUTPUT_END)
            and terminal.visible_lines() == expected_lines
            and (terminal.screen.cursor.x, terminal.screen.cursor.y) == cursor
            and [
                terminal.backgrounds(row, 0, terminal._columns)
                for row in range(terminal._rows)
            ]
            == expected_backgrounds
        )

    terminal.read_until_screen(frame_matches)
    assert terminal.visible_lines() == expected_lines
    for row in range(terminal._rows):
        assert (
            terminal.backgrounds(row, 0, terminal._columns)
            == expected_backgrounds[row]
        )
    assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == cursor


def _joined_letters(lines):
    """Screen text with row breaks and the spaces between words removed."""
    return "".join(lines).replace(" ", "")


def _read_event(descriptor, expected):
    readable, _, _ = select.select([descriptor], [], [], 5)
    if not readable:
        raise TimeoutError(expected)
    assert os.read(descriptor, len(expected)) == expected


@contextmanager
def _gated_terminal(program, *, rows=24, columns=80, activity=False):
    child_read, parent_write = os.pipe()
    with os.fdopen(parent_write, "wb", buffering=0) as release:
        with os.fdopen(child_read, "rb", buffering=0):
            terminal = PtyProcess(
                program(child_read),
                rows=rows,
                columns=columns,
                pass_fds=(child_read,),
                activity=activity,
            )
        with terminal:
            try:
                yield terminal, release
            finally:
                release.close()


def _screen_from_output(output, *, rows, columns):
    screen = pyte.Screen(columns, rows)
    pyte.Stream(screen).feed(output.decode(errors="replace"))
    return screen


@pytest.mark.parametrize("prompt", ["", "\x1b[48;2;24;24;24m"])
def test_activity_updates_without_input_and_preserves_draft_and_output(prompt):
    release_read, release_write = os.pipe()
    program = f"""
import os
import threading

from tests.terminal.fixtures import renderer_for
import sys
from clive.terminal.input import TerminalSubmission
from clive.worker_thread import Shutdown

class Activity:
    def __init__(self):
        self.lock = threading.Lock()
        self.value = "idle"

    def status(self):
        with self.lock:
            return self.value

    def change(self, value):
        with self.lock:
            self.value = value

shutdown = Shutdown()
activity = Activity()
renderer = renderer_for(sys.stdout, shutdown, 1)
renderer.configure_activity(activity.status, 0.05)
renderer.start_editing({prompt!r})
renderer.render("abcdefghijZ", 5)
renderer.flush()
os.read({release_read}, 1)
activity.change("working")
os.read({release_read}, 1)
activity.change("waiting")
os.read({release_read}, 1)
activity.change("idle")
os.read({release_read}, 1)
renderer.write("reply\\n")
renderer.flush()
os.read({release_read}, 1)
submission = TerminalSubmission("abcdefghijZ")
renderer.submit(submission)
renderer.commit_submission(submission)
renderer.close()
shutdown.close()
"""
    terminal = PtyProcess(program, rows=8, columns=10, pass_fds=(release_read,))
    os.close(release_read)
    try:

        def frame_is(marker, *, reply=False):
            lines = [f"{marker} abcdefgh", "  ijZ"]
            if reply:
                lines.insert(0, "reply")
            return (
                terminal.output.endswith(SYNCHRONIZED_OUTPUT_END)
                and terminal.visible_lines()[: len(lines)] == lines
                and (terminal.screen.cursor.x, terminal.screen.cursor.y)
                == (7, int(reply))
            )

        terminal.read_until_screen(lambda: frame_is("·"))
        if prompt:
            for row in range(2):
                assert (
                    terminal.backgrounds(row, 0, 10)
                    == [ENTRY_BACKGROUND_COLOR] * 10
                )
        os.write(release_write, b"W")
        terminal.read_until_screen(
            lambda: any(frame_is(marker) for marker in "|/-\\")
        )
        first_marker = terminal.visible_lines()[0][0]
        terminal.read_until_screen(
            lambda: any(
                frame_is(marker) for marker in "|/-\\" if marker != first_marker
            )
        )
        os.write(release_write, b"?")
        terminal.read_until_screen(lambda: frame_is("?"))
        os.write(release_write, b"I")
        terminal.read_until_screen(lambda: frame_is("·"))
        os.write(release_write, b"O")
        terminal.read_until_screen(lambda: frame_is("·", reply=True))
        os.write(release_write, b"S")
        assert terminal.wait() == 0
        assert terminal.visible_lines()[:3] == ["reply", "abcdefghij", "Z"]
    finally:
        os.close(release_write)
        terminal.close()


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


def test_editor_repairs_terminal_mode_on_entry_and_exit():
    return_code, output = _run_editor(b"done\r")
    control = NORMAL_CURSOR_KEY_MODE.encode()

    assert return_code == 0, output.decode(errors="replace")
    assert output.index(control) < output.index(EDITING_STARTED)
    assert output.rindex(control) > output.index(b"\x1b[?2004l")
    assert b"\x1b[?1007" not in output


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


@pytest.mark.parametrize("deferred", [False, True])
def test_submitted_rows_fill_band_without_changing_draft_or_response(deferred):
    release_read, release_write = os.pipe()
    events_read, events_write = os.pipe()
    program = f"""
import os

from tests.terminal.fixtures import renderer_for
import sys
from clive.terminal.input import TerminalSubmission
from clive.worker_thread import Shutdown

shutdown = Shutdown()
renderer = renderer_for(sys.stdout, shutdown, 1)
renderer.start_editing("\\x1b[48;2;24;24;24m")
submission = TerminalSubmission("abcdefghijZ\\nshort")
renderer.render(submission.text, 17)
renderer.submit(submission)
if not {deferred!r}:
    renderer.commit_submission(submission)
renderer.render("draft", 5)
renderer.flush()
os.write({events_write}, b"P")
os.read({release_read}, 1)
if {deferred!r}:
    renderer.commit_submission(submission)
renderer.write("\\x1b[0mreply\\n")
renderer.flush()
os.write({events_write}, b"R")
os.read({release_read}, 1)
renderer.close()
shutdown.close()
"""
    terminal = PtyProcess(
        program, rows=8, columns=10, pass_fds=(release_read, events_write)
    )
    os.close(release_read)
    os.close(events_write)
    try:
        _read_event(events_read, b"P")
        terminal.read_until_screen(
            lambda: (
                terminal.output.endswith(SYNCHRONIZED_OUTPUT_END)
                and b"draft" in terminal.output
            )
        )
        assert terminal.visible_lines() == [
            "abcdefghij",
            "Z",
            "short",
            "draft",
            "",
            "",
            "",
            "",
        ]
        for row, text in enumerate(("abcdefghij", "Z", "short")):
            assert terminal.backgrounds(row, 0, 10) == ["183f48"] * 10
            assert terminal.foregrounds(row, 0, len(text)) == [
                USER_FOREGROUND_COLOR
            ] * len(text)
        assert terminal.backgrounds(3, 0, 10) == [ENTRY_BACKGROUND_COLOR] * 10

        os.write(release_write, b"1")
        _read_event(events_read, b"R")
        terminal.read_until_screen(
            lambda: (
                terminal.output.endswith(SYNCHRONIZED_OUTPUT_END)
                and terminal.visible_lines()[:5]
                == ["abcdefghij", "Z", "short", "reply", "draft"]
            )
        )
        assert terminal.visible_lines() == [
            "abcdefghij",
            "Z",
            "short",
            "reply",
            "draft",
            "",
            "",
            "",
        ]
        for row in range(3):
            assert terminal.backgrounds(row, 0, 10) == ["183f48"] * 10
        assert terminal.backgrounds(3, 0, 10) == ["default"] * 10
        assert terminal.backgrounds(4, 0, 10) == [ENTRY_BACKGROUND_COLOR] * 10
    finally:
        with suppress(OSError):
            os.write(release_write, b"1")
        os.close(release_write)
        os.close(events_read)
        terminal.close()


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
        input_history=InputHistory(),
        completion_engine=default_engine(),
        stop=None,
        terminal_input=TerminalInput(),
        input_poll_seconds=0.01,
        escape_sequence_seconds=0.01,
    )
    editor._characters = list("draft")
    editor._cursor = len(editor._characters)

    assert editor._handle_key(CTRL_Z, editor._terminal_input) is None
    assert events == ["renderer-suspend", "process-suspend", "renderer-resume"]
    assert "".join(editor._characters) == "draft"


def test_raw_terminal_input_calls_hook_before_restore(monkeypatch):
    class Input:
        def fileno(self):
            return 12

    previous_settings = [1, 2, 3, 4, 5, 6, [7]]
    events = []
    monkeypatch.setattr(sys, "stdin", Input())
    monkeypatch.setattr(
        termios, "tcgetattr", lambda _descriptor: previous_settings
    )
    monkeypatch.setattr(
        "clive.terminal.input.tty.setraw",
        lambda _descriptor: events.append("raw"),
    )
    monkeypatch.setattr(
        termios,
        "tcsetattr",
        lambda _descriptor, _when, _settings: events.append("restore"),
    )

    with raw_terminal_input(lambda: events.append("snapshot")):
        pass

    assert events == ["raw", "snapshot", "restore"]


def test_command_output_newlines_return_to_column_zero_in_raw_mode(tmp_path):
    output_path = tmp_path / "output.log"
    write_output(output_path, b"first\nsecond\n", kind="terminal")
    program = (
        "from contextlib import redirect_stdout\n"
        "from pathlib import Path\n"
        "from clive.session.rendering import display_xml\n"
        "from clive.terminal.input import raw_terminal_input\n"
        "from tests.terminal.fixtures import renderer_for\n"
        "import sys\n"
        "from clive.worker_thread import Shutdown\n"
        "shutdown = Shutdown()\n"
        "renderer = renderer_for(sys.stdout, shutdown, 1)\n"
        "with raw_terminal_input(), redirect_stdout(renderer):\n"
        "    display_xml(\n"
        "        '<command-output path=\"output.log\"/>', True,\n"
        f"        'one-dark', Path({str(tmp_path)!r}),\n"
        "    )\n"
        "renderer.close()\n"
        "shutdown.close()\n"
    )
    with PtyProcess(program) as terminal:
        assert terminal.wait() == 0

        assert b"first\r\nsecond\r\n" in terminal.output
        assert terminal.visible_lines()[:2] == ["first", "second"]


def test_session_stops_renderer_before_restoring_terminal_input():
    with PtyProcess(_command_session_program()) as terminal:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"\x04")

        return_code = terminal.wait()

        assert return_code == 0, bytes(terminal.output).decode(errors="replace")


def test_raw_terminal_suspend_restores_settings_around_stop(monkeypatch):
    previous_settings = [1, 2, 3, 4, 5, 6, [7]]
    events = []
    terminal_input = RawTerminalInput(12)
    terminal_input._previous_settings = previous_settings

    monkeypatch.setattr(
        termios,
        "tcsetattr",
        lambda descriptor, when, settings: events.append((
            "restore",
            descriptor,
            when,
            settings,
        )),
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


def test_closing_colon_completes_an_emoji_name():
    return_code, output = _run_editor(b"ship it :rocket:\r")
    expected = "ship it \U0001f680"

    assert return_code == 0, output.decode(errors="replace")
    assert f"RESULT={expected!r}".encode() in output


def test_tab_extends_an_emoji_name_then_completes_it():
    return_code, output = _run_editor(b":roc\t\t\r")
    expected = "\U0001faa8"

    assert return_code == 0, output.decode(errors="replace")
    assert f"RESULT={expected!r}".encode() in output


def test_tab_outside_an_emoji_name_still_inserts_a_tab():
    return_code, output = _run_editor(b"12:30\t\r")

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='12:30\\t'" in output


def test_emoji_suggestions_appear_below_the_input():
    with _editor_terminal() as terminal:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b":rocke")
        terminal.read_until_screen(
            lambda: any(":rocket:" in line for line in terminal.visible_lines())
        )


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


@pytest.mark.parametrize(
    ("keys", "history", "expected"),
    [
        pytest.param(
            b"\x12beta\r",
            ("alpha", "first beta", "new beta"),
            "new beta",
            id="latest-match",
        ),
        pytest.param(
            b"\x12missing\r", ("alpha", "beta"), "missing", id="no-match"
        ),
        pytest.param(
            b"\x12\r", ("alpha", "latest"), "latest", id="empty-query"
        ),
        pytest.param(
            b"\x12beta\x12\r",
            ("alpha", "first beta", "new beta"),
            "first beta",
            id="older-match",
        ),
        pytest.param(
            b"\x12beta\x12\x12\r",
            ("alpha", "first beta", "new beta"),
            "first beta",
            id="exhausted-matches",
        ),
        pytest.param(
            b"\x12betaz\x7f\r",
            ("first beta", "new beta"),
            "new beta",
            id="backspace-broadens-query",
        ),
        pytest.param(
            b"\x12beta\x1b[DX\r", ("new beta",), "new betXa", id="edit-match"
        ),
        pytest.param(
            b"needle\x12\r",
            ("old needle", "other", "new needle"),
            "new needle",
            id="draft-seeds-query",
        ),
    ],
)
def test_control_r_search_and_submission(keys, history, expected):
    return_code, output = _run_editor(keys, history=history)

    assert return_code == 0, output.decode(errors="replace")
    assert f"RESULT={expected!r}".encode() in output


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
    colored_second_input = ENTRY_BACKGROUND + b"two"
    with _gated_terminal(_streaming_session_program) as (terminal, release):
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"one\r")
        terminal.read_until(b"FIRST")
        terminal.write(b"two\r")
        terminal.read_until(colored_second_input)
        release.write(b"1")
        release.close()
        terminal.read_until(b"THIRD")
        terminal.write(b"/exit\r")
        return_code = terminal.wait()
        output = bytes(terminal.output)

    assert return_code == 0, output.decode(errors="replace")
    assert b"REQUESTS=2" in output
    second_response = output.index(b"SECOND")
    committed_second_input = output.index(
        USER_BACKGROUND + ERASE_TO_LINE_END + USER_BACKGROUND + b"two",
        second_response,
    )
    third_response = output.index(b"THIRD", committed_second_input)
    assert second_response < committed_second_input < third_response


def test_active_text_and_unused_row_cells_have_entry_background():
    colored_text = (
        ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"alpha beta"
    )
    with _editor_terminal(rows=5, columns=20) as terminal:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"alpha beta")
        terminal.read_until(colored_text)
        terminal.settle()

        row = terminal.row_containing("alpha beta")
        assert terminal.backgrounds(row, 0, 20) == [ENTRY_BACKGROUND_COLOR] * 20


def test_fresh_empty_prompt_has_entry_background_before_typing():
    with _command_terminal(rows=4, columns=30) as terminal:
        terminal.read_until(EDITING_STARTED)
        terminal.read_until(ENTRY_BACKGROUND)
        terminal.settle()

        assert terminal.visible_lines() == ["·", "", "", ""]
        assert terminal.backgrounds(0, 0, 30) == [ENTRY_BACKGROUND_COLOR] * 30
        assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == (2, 0)


def test_each_keypress_redraw_is_one_synchronized_visible_frame():
    with _editor_terminal(rows=4, columns=20) as terminal:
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
    colored_input = ENTRY_BACKGROUND + b"hello"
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

        assert terminal.visible_lines()[0] == "hello"
        assert terminal.visible_lines()[1] in tuple("|/-\\")
        assert terminal.backgrounds(0, 0, 30) == [USER_BACKGROUND_COLOR] * 30
        assert terminal.backgrounds(1, 0, 30) == [ENTRY_BACKGROUND_COLOR] * 30
        assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == (2, 1)
    finally:
        with suppress(OSError):
            os.write(release_write, b"1")
            os.close(release_write)
        os.close(started_read)
        terminal.close()


def test_repeated_empty_return_scrolls_unformatted_terminal_lines():
    with _command_terminal(rows=4, columns=30) as terminal:
        terminal.read_until(EDITING_STARTED)
        terminal.settle()
        newline_count = terminal.output.count(b"\r\n")
        terminal.write(b"\r\r\r")
        terminal.read_until(b"\r\n", occurrences=newline_count + 3)
        terminal.read_until_screen(
            lambda: (
                terminal.visible_lines()[-1] == "·"
                and terminal.output.endswith(SYNCHRONIZED_OUTPUT_END)
            )
        )

        assert terminal.visible_lines() == ["", "", "", "·"]
        for row in range(3):
            assert terminal.backgrounds(row, 0, 30) == ["default"] * 30
        assert terminal.backgrounds(3, 0, 30) == [ENTRY_BACKGROUND_COLOR] * 30
        assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == (2, 3)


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
    colored_input = ENTRY_BACKGROUND + b"hello"
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"hello")
        terminal.read_until(colored_input)
        terminal.write(b"\x1b[13;2uworld")
        terminal.read_until(b"world\x1b[0m")
        terminal.settle()

        readable, _, _ = select.select([started_read], [], [], 0.1)
        assert not readable
        assert terminal.visible_lines()[:2] == ["· hello", "  world"]
        for row in range(2):
            assert (
                terminal.backgrounds(row, 0, 30)
                == [ENTRY_BACKGROUND_COLOR] * 30
            )
        assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == (7, 1)
    finally:
        with suppress(OSError):
            os.write(release_write, b"1")
            os.close(release_write)
        os.close(started_read)
        terminal.close()


def test_streaming_style_resets_do_not_remove_editor_background():
    colored_second_input = ENTRY_BACKGROUND + b"two"
    with _gated_terminal(_streaming_session_program, rows=5, columns=30) as (
        terminal,
        release,
    ):
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"one\r")
        terminal.read_until(b"FIRST")
        terminal.write(b"two")
        terminal.read_until(colored_second_input)
        redraw_count = terminal.output.count(colored_second_input)
        release.write(b"1")
        release.close()
        terminal.read_until(b"SECOND")
        terminal.read_until(colored_second_input, occurrences=redraw_count + 1)
        # The renderer can immediately erase an intermediate redraw while
        # processing the remaining streamed output, then draw the editor in
        # its final position. Assert only after that output batch settles.
        terminal.settle()

        row = terminal.row_containing("two")
        assert terminal.backgrounds(row, 0, 30) == [ENTRY_BACKGROUND_COLOR] * 30


def test_submission_racing_response_preserves_screen_order_and_columns():
    with _gated_terminal(_streaming_session_program, rows=8, columns=40) as (
        terminal,
        release,
    ):
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"one\r")
        terminal.read_until(b"FIRST")
        terminal.write(b"two\r")
        release.write(b"1")
        release.close()
        terminal.read_until(b"THIRD")
        terminal.read_until_screen(
            lambda: (
                terminal.output.endswith(SYNCHRONIZED_OUTPUT_END)
                and "·" in terminal.visible_lines()
            )
        )

        lines = terminal.visible_lines()
        assert [line for line in lines if line] == [
            "one",
            "FIRST SECOND",
            "two",
            "THIRD",
            "·",
        ]
        second_input_row = terminal.row_containing("two")
        assert (
            terminal.backgrounds(second_input_row, 0, 40)
            == [USER_BACKGROUND_COLOR] * 40
        )
        assert (
            terminal.foregrounds(second_input_row, 0, 3)
            == [USER_FOREGROUND_COLOR] * 3
        )
        response_row = terminal.row_containing("THIRD")
        assert (
            terminal.foregrounds(response_row, 0, 5)
            == [RESPONSE_FOREGROUND_COLOR] * 5
        )


@pytest.mark.parametrize("waiting", [False, True])
def test_multiple_messages_during_response_share_the_next_request(waiting):
    def program(descriptor):
        return _streaming_session_program(descriptor, waiting=waiting)

    with _gated_terminal(program, rows=10, columns=40) as (terminal, release):
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"one\r")
        terminal.read_until(b"FIRST")
        terminal.write(b"two\rthree\r")
        terminal.read_until_screen(lambda: terminal.screen.cursor.y == 4)
        release.write(b"1")
        release.close()
        terminal.read_until(b"THIRD")
        terminal.read_until_screen(
            lambda: (
                terminal.output.endswith(SYNCHRONIZED_OUTPUT_END)
                and "·" in terminal.visible_lines()
            )
        )

        assert [line for line in terminal.visible_lines() if line] == [
            "one",
            "FIRST SECOND",
            "two",
            "three",
            "THIRD",
            "·",
        ]
        assert terminal.visible_lines()[:5] == [
            "one",
            "FIRST SECOND",
            "two",
            "three",
            "THIRD",
        ]
        terminal.write(b"/exit\r")
        assert terminal.wait() == 0
        assert b"REQUESTS=2" in terminal.output


def test_five_messages_interleave_after_running_tool_without_interrupt():
    release_read, release_write = os.pipe()
    started_read, started_write = os.pipe()
    program = f"""
import io
import os
import tempfile
from pathlib import Path
from clive.configuration import ConfigView
from clive.configuration import load_config
from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.loop import AiSession
from clive.session.loop import run_session
from clive.session.loop import SessionTimeouts
from clive.tools.result import ToolResult
from clive.tools.tool import ResultPresentation
from tests.session.test_loop import ToolModel
from tests.terminal.fixtures import interactive_owners
from tests.tool_server import NamedTestTool
from tests.tool_server import TestToolClient

class Model(ToolModel):
    reasoning_effort = None

    def model_names(self):
        return ()

    def _final(self):
        texts = [item['content'][0]['text'] for item in self.inputs[1][-5:]]
        assert texts == ['<user>' + word + '</user>'
                         for word in ('one', 'two', 'three', 'four', 'five')]
        return (yield from super()._final())

class TerminalTestTool(NamedTestTool):
    def from_dict(self, fields, inputs):
        return TerminalTestTool(
            self._client, self.name, fields=fields, inputs=inputs
        )

    def present_compact(self, arguments, output, *, detail_path=None):
        return ResultPresentation('text', output.text)

class Tools(TestToolClient):
    def entries(self):
        return [self.entry({{
            'type': 'function', 'name': 'fs',
            'parameters': {{'type': 'object', 'properties': {{}}}},
        }}, TerminalTestTool(self, 'fs'))]

    def invoke(self, name, fields, inputs, cancel, output_path):
        os.write({started_write}, b'S')
        os.read({release_read}, 1)
        assert not cancel.is_cancelled
        return ToolResult('TOOL END')

with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    history = ConversationHistory(HistoryStore(root / 'conversation.jsonl'))
    model = Model()
    with load_config(None) as config, interactive_owners(root, config) as pair:
        owner, settings = pair
        # Quiet-period timing is checked with explicit moments in test_carpet.
        # This scenario checks interleaving with the real strip visible.
        waiting = ConfigView({{
            **config.display.waiting.as_dict(), 'quiet_seconds': 0,
        }})
        with (root / 'prefix.log').open('w+b') as prefix:
            run_session(
                io.StringIO(), prefix, io.StringIO(), root,
                ai_sessions=[AiSession(
                    'primary', model, history, primary=True, owner=owner,
                    tool_client=Tools(),
                )],
                quiet=True, color=True, max_shell_output_bytes=10000,
                max_background_jobs=8,
                timeouts=SessionTimeouts.from_config(config.timeouts),
                waiting_config=waiting, **settings,
            )
    assert len(model.inputs) == 2
    history.close()
"""
    terminal = PtyProcess(
        program, rows=30, columns=100, pass_fds=(release_read, started_write)
    )
    os.close(release_read)
    os.close(started_write)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"start\r")
        _read_event(started_read, b"S")
        terminal.write(b"one\rtwo\rthree\rfour\rfive\rdraft")
        terminal.read_until_screen(
            lambda: any(
                line.endswith(" draft") for line in terminal.visible_lines()
            )
        )
        # The wave may be anywhere in the strip, not at its first column.
        terminal.read_until_screen(
            lambda: any(
                terminal.screen.buffer[row][column].bg
                not in {"default", ENTRY_BACKGROUND_COLOR}
                for row in range(30)
                for column in range(100)
            )
        )
        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: "done" in terminal.visible_lines())
        # A completed response frame may still include the waiting strip.
        # Its removal must put the draft directly below the response.
        terminal.read_until_screen(
            lambda: (
                terminal.output.endswith(SYNCHRONIZED_OUTPUT_END)
                and terminal.visible_lines()[
                    terminal.screen.cursor.y - 1 : terminal.screen.cursor.y + 1
                ]
                == ["done", "· draft"]
            )
        )
        lines = terminal.visible_lines()
        start = lines.index("one")
        assert lines[start : start + 7] == [
            "one",
            "two",
            "three",
            "four",
            "five",
            "done",
            "· draft",
        ]
        assert lines.index("start") < lines.index("TOOL END") < start
        terminal.write(b"\x15/exit\r")
        assert terminal.wait() == 0
    finally:
        os.close(started_read)
        os.close(release_write)
        terminal.close()


def test_burst_text_and_empty_returns_preserve_lines_and_request_count():
    with _gated_terminal(_streaming_session_program, rows=10, columns=40) as (
        terminal,
        release,
    ):
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"one\r")
        terminal.read_until(b"FIRST")
        terminal.write(b"\rtwo\r")
        release.write(b"1")
        release.close()
        terminal.read_until(b"THIRD")
        terminal.read_until_screen(
            lambda: (
                terminal.output.endswith(SYNCHRONIZED_OUTPUT_END)
                and "·" in terminal.visible_lines()
            )
        )

        lines = terminal.visible_lines()
        assert lines[:6] == ["one", "FIRST SECOND", "", "two", "THIRD", "·"]


def test_character_stream_preserves_multiline_editor_after_every_delta():
    with _gated_terminal(
        _character_stream_session_program, rows=8, columns=30, activity=True
    ) as (terminal, release):
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"go\r")
        for character in b"ABC":
            release.write(b"1")
            terminal.read_until(bytes([character]))
        terminal.write(b"left\x1b[13;2uright")
        terminal.read_until(b"right\x1b[0m")
        _assert_frame(
            terminal,
            ["go", "A B C", "left", "right"],
            dark_rows={2, 3},
            user_rows={0},
            cursor=(5, 3),
        )

        for index, character in enumerate(b"DEFGHIJ", start=4):
            release.write(b"1")
            terminal.read_until(bytes([character]))
            _assert_frame(
                terminal,
                ["go", " ".join("ABCDEFGHIJ"[:index]), "left", "right"],
                dark_rows={2, 3},
                user_rows={0},
                cursor=(5, 3),
            )


@pytest.mark.parametrize("key", INTERRUPT_KEY_BYTES)
def test_abandoning_right_after_submitting_is_not_missed(key):
    """The gap before the worker starts still counts as a request."""
    with _gated_terminal(
        _character_stream_session_program, rows=6, columns=30
    ) as (terminal, release):
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"go\r" + key)
        # Nothing has streamed yet, so waking the stream once is enough
        # for it to see the interrupt before showing anything.
        for _ in range(4):
            if "interrupted" in terminal.visible_lines():
                break
            with suppress(OSError):
                release.write(b"1")
            terminal.settle()

        shown = [line for line in terminal.visible_lines() if line]
        assert "interrupted" in shown
        assert not any(line.startswith("A B") for line in shown)


@pytest.mark.parametrize("key", INTERRUPT_KEY_BYTES)
def test_abandoning_a_response_stops_it_and_keeps_the_draft(key):
    with _gated_terminal(
        _character_stream_session_program, rows=6, columns=30
    ) as (terminal, release):
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"go\r")
        release.write(b"111")
        terminal.read_until_screen(
            lambda: any(
                line.startswith("A B C") for line in terminal.visible_lines()
            )
        )
        terminal.write(b"keep")
        terminal.read_until_screen(
            lambda: any(
                line.endswith(" keep") for line in terminal.visible_lines()
            )
        )

        terminal.write(key)
        # The stream blocks between characters, so it only notices the
        # interrupt once another character wakes it. Six releases leave
        # the tenth unsent, so the response cannot finish on its own.
        for _ in range(6):
            if "interrupted" in terminal.visible_lines():
                break
            with suppress(OSError):
                release.write(b"1")
            terminal.settle()

        shown = [line for line in terminal.visible_lines() if line]
        assert "interrupted" in shown
        # What arrived before the keypress stays; the rest never runs.
        assert any(line.startswith("A B C") for line in shown)
        assert not any("A B C D E F G H I J" in line for line in shown)
        assert "· keep" in shown


@pytest.mark.parametrize(
    ("command", "repaints"),
    [(b"/restart\r", False), (b"/restart --repaint\r", True)],
)
def test_restart_repaints_the_journal_only_when_requested(command, repaints):
    with PtyProcess(
        _restart_command_session_program(), rows=4, columns=30
    ) as terminal:
        terminal.read_until(EDITING_STARTED)
        terminal.settle()
        assert "recent journal" not in terminal.visible_lines()

        terminal.write(command)
        terminal.read_until(EDITING_STARTED, occurrences=2)
        terminal.settle()

        assert ("recent journal" in terminal.visible_lines()) is repaints

        terminal.write(b"/exit\r")
        assert terminal.wait() == 0


def test_journal_replay_can_exceed_renderer_operation_timeout():
    with PtyProcess(_slow_journal_replay_program()) as terminal:
        terminal.read_until(b"REPLAY FINISHED")

        assert terminal.wait() == 0


def test_journal_replay_replaces_output_in_place():
    with PtyProcess(REPLACING_JOURNAL_REPLAY_PROGRAM) as terminal:
        assert terminal.wait() == 0

        lines = terminal.visible_lines()
        assert "final row" in lines
        assert "draft row" not in lines


def test_streaming_pipe_table_rerenders_in_place():
    with _gated_terminal(
        _table_stream_session_program, rows=10, columns=50
    ) as (terminal, release):
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"show\r")

        release.write(b"1")
        terminal.read_until_screen(
            lambda: any("alpha" in line for line in terminal.visible_lines())
        )
        assert not any("beta" in line for line in terminal.visible_lines())

        release.write(b"1")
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

        release.write(b"1")
        terminal.settle()
        terminal.write(b"/exit\r")
        assert terminal.wait() == 0


def test_bracketed_multiline_paste_is_colored_then_submits_once():
    with _gated_terminal(_streaming_session_program, rows=6, columns=30) as (
        terminal,
        release,
    ):
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"\x1b[200~alpha\nbeta\x1b[201~")
        terminal.read_until(b"beta\x1b[0m")
        terminal.settle()

        assert terminal.visible_lines()[:2] == ["· alpha", "  beta"]
        for row in range(2):
            assert (
                terminal.backgrounds(row, 0, 30)
                == [ENTRY_BACKGROUND_COLOR] * 30
            )

        terminal.write(b"\r")
        terminal.read_until(b"FIRST")
        terminal.settle()
        assert terminal.visible_lines()[:3] == ["alpha", "beta", "FIRST"]
        release.write(b"1")


def test_unicode_width_and_combining_mark_place_cursor_correctly():
    text = "a界e\u0301"
    encoded = text.encode()
    with _editor_terminal(rows=4, columns=10) as terminal:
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


def test_history_recall_repaints_unformatted_line_as_editor():
    with _command_terminal(rows=8, columns=40) as terminal:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"/help\r")
        terminal.read_until(b"/exit     leave Clive")
        terminal.settle()
        terminal.write(b"\x1b[A")
        recalled = ENTRY_BACKGROUND + b"/help"
        terminal.read_until(recalled)
        terminal.settle()

        rows = [
            row
            for row, line in enumerate(terminal.visible_lines())
            if "/help" in line
            and terminal.backgrounds(row, 0, 40)
            == [ENTRY_BACKGROUND_COLOR] * 40
        ]
        assert len(rows) == 1
        row = rows[0]
        assert terminal.backgrounds(row, 0, 40) == [ENTRY_BACKGROUND_COLOR] * 40
        assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == (7, row)


@pytest.mark.parametrize(
    "keys",
    [
        b"draft\x1bOA\x1bOB\x1bODX\x1bOCY\r",
        b"draft\x1b[A\x1b[B\x1b[DX\x1b[CY\r",
        b"draft\x10\x0e\x02X\x06Y\r",
    ],
)
def test_navigation_keys_edit_and_restore_history_draft(keys):
    return_code, output = _run_editor(keys, history=("latest",))

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='drafXtY'" in output


@pytest.mark.parametrize(
    ("left", "right", "up", "down"),
    [
        (b"\x1b[D", b"\x1b[C", b"\x1b[A", b"\x1b[B"),
        (b"\x02", b"\x06", b"\x10", b"\x0e"),
    ],
)
def test_navigation_keys_clamp_at_cursor_and_history_bounds(
    left, right, up, down
):
    keys = b"abc" + up * 3 + down * 3 + left * 5 + b"X" + right * 5 + b"Y\r"
    return_code, output = _run_editor(keys, history=("first", "last"))

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='XabcY'" in output


@pytest.mark.parametrize(
    ("text", "columns", "position", "lines"),
    [
        ("", 3, (0, 0), [""]),
        ("a界", 3, (0, 3), ["a界"]),
        ("a界e\u0301", 3, (1, 1), ["a界", "e\u0301"]),
        ("Ａb", 2, (1, 1), ["Ａ", "b"]),
        ("e\u0301\n界", 2, (1, 2), ["e\u0301", "界"]),
    ],
)
def test_input_layout_preserves_empty_wide_and_combining_text(
    text, columns, position, lines
):
    assert _screen_position(text, columns, 0) == position
    assert _visual_lines(text, columns) == lines


def test_resize_during_character_stream_preserves_response_and_draft():
    with _gated_terminal(
        _character_stream_session_program, rows=8, columns=20
    ) as (terminal, release):
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"go\r")
        release.write(b"11")
        terminal.read_until(b"B")
        terminal.write(b"long-draft-text")
        terminal.read_until(b"long-draft-text")
        terminal.resize(8, 10)
        release.write(b"11111111")
        terminal.read_until_screen(
            lambda: "ABCDEFGHIJ" in _joined_letters(terminal.visible_lines())
        )
        terminal.settle()

        assert "ABCDEFGHIJ" in _joined_letters(terminal.visible_lines())
        draft_rows = terminal.visible_lines()[terminal.screen.cursor.y - 1 :]
        assert "long-draft-text" in "".join(line[2:] for line in draft_rows)


def test_carriage_return_shell_output_overwrites_without_cursor_drift():
    with _command_terminal(rows=8, columns=40) as terminal:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"!printf 'step1\\rstep2\\nfinal\\n'\r")
        terminal.read_until(b"final")
        terminal.settle()

        lines = [line for line in terminal.visible_lines() if line]
        assert "step2" in lines
        assert "final" in lines
        assert all(line == line.lstrip() for line in lines)


def test_startup_header_lines_begin_at_column_zero_in_raw_mode():
    with _command_terminal(quiet=False, rows=10) as terminal:
        terminal.read_until(EDITING_STARTED)
        terminal.settle()

        lines = [line for line in terminal.visible_lines() if line]
        assert lines[0] == "CLIVE / 0.1.0"
        assert lines[1] == "  model    test / test"
        assert lines[2] == "  auth     signed in"
        assert lines[3].startswith("  session  /")


def test_complete_two_turn_interaction_matches_every_rendered_frame():
    release_read, release_write = os.pipe()
    events_read, events_write = os.pipe()
    terminal = PtyProcess(
        _frame_controlled_session_program(release_read, events_write),
        rows=10,
        columns=20,
        pass_fds=(release_read, events_write),
        activity=True,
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
            terminal,
            ["hi", "there", ""],
            dark_rows={2},
            user_rows={0, 1},
            cursor=(0, 2),
        )

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: terminal.visible_lines()[2] == "A")
        _assert_frame(
            terminal,
            ["hi", "there", "A", ""],
            dark_rows={3},
            user_rows={0, 1},
            cursor=(0, 3),
        )

        terminal.write(b"next")
        terminal.read_until(b"next\x1b[0m")
        _assert_frame(
            terminal,
            ["hi", "there", "A", "next"],
            dark_rows={3},
            user_rows={0, 1},
            cursor=(4, 3),
        )

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: terminal.visible_lines()[2] == "A B")
        _assert_frame(
            terminal,
            ["hi", "there", "A B", "next"],
            dark_rows={3},
            user_rows={0, 1},
            cursor=(4, 3),
        )

        terminal.write(b"\r")
        terminal.read_until_screen(lambda: terminal.screen.cursor.y == 4)
        _assert_frame(
            terminal,
            ["hi", "there", "A B", "next", ""],
            dark_rows={4},
            user_rows={0, 1, 3},
            cursor=(0, 4),
        )

        os.write(release_write, b"1")
        _read_event(events_read, b"S2")
        terminal.read_until_screen(
            lambda: terminal.visible_lines()[2] == "A B C"
        )
        _assert_frame(
            terminal,
            ["hi", "there", "A B C", "next", ""],
            dark_rows={4},
            user_rows={0, 1, 3},
            cursor=(0, 4),
        )

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: terminal.visible_lines()[4] == "D")
        _assert_frame(
            terminal,
            ["hi", "there", "A B C", "next", "D", ""],
            dark_rows={5},
            user_rows={0, 1, 3},
            cursor=(0, 5),
        )

        terminal.write(b"draft")
        terminal.read_until(b"draft\x1b[0m")
        _assert_frame(
            terminal,
            ["hi", "there", "A B C", "next", "D", "draft"],
            dark_rows={5},
            user_rows={0, 1, 3},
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
            ["hi", "there", "A B C", "next", "D", ""],
            dark_rows={5},
            user_rows={0, 1, 3},
            cursor=(0, 5),
        )

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: terminal.visible_lines()[4] == "D E")
        _assert_frame(
            terminal,
            ["hi", "there", "A B C", "next", "D E", ""],
            dark_rows={5},
            user_rows={0, 1, 3},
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
        activity=True,
    )
    os.close(release_read)
    os.close(events_write)
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"one\r")
        _read_event(events_read, b"S1")
        _assert_frame(
            terminal, ["one", ""], dark_rows={1}, user_rows={0}, cursor=(0, 1)
        )

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: terminal.visible_lines()[1] == "A")
        terminal.write(b"two\r")
        terminal.read_until_screen(lambda: terminal.screen.cursor.y == 3)
        _assert_frame(
            terminal,
            ["one", "A", "two", ""],
            dark_rows={3},
            user_rows={0, 2},
            cursor=(0, 3),
        )

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: terminal.visible_lines()[1] == "A B")
        _assert_frame(
            terminal,
            ["one", "A B", "two", ""],
            dark_rows={3},
            user_rows={0, 2},
            cursor=(0, 3),
        )

        os.write(release_write, b"1")
        _read_event(events_read, b"S2")
        terminal.read_until_screen(
            lambda: terminal.visible_lines()[1] == "A B C"
        )
        _assert_frame(
            terminal,
            ["one", "A B C", "two", ""],
            dark_rows={3},
            user_rows={0, 2},
            cursor=(0, 3),
        )

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: "D" in terminal.visible_lines())
        _assert_frame(
            terminal,
            ["A B C", "two", "D", ""],
            dark_rows={3},
            user_rows={1},
            cursor=(0, 3),
        )

        terminal.write(b"x")
        terminal.read_until(b"x\x1b[0m")
        _assert_frame(
            terminal,
            ["A B C", "two", "D", "x"],
            dark_rows={3},
            user_rows={1},
            cursor=(1, 3),
        )

        os.write(release_write, b"1")
        terminal.read_until_screen(lambda: "D E" in terminal.visible_lines())
        _assert_frame(
            terminal,
            ["A B C", "two", "D E", "x"],
            dark_rows={3},
            user_rows={1},
            cursor=(1, 3),
        )
    finally:
        with suppress(OSError):
            os.close(release_write)
        os.close(events_read)
        terminal.close()


@pytest.mark.parametrize("output_length", [9, 10, 11, 19, 20, 21])
def test_output_at_right_margin_preserves_every_character(output_length):
    output_text = "X" * output_length

    def program(descriptor):
        return _renderer_output_program(descriptor, output_text)

    colored_draft = (
        ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"draft"
    )
    with _gated_terminal(program, rows=8, columns=10) as (terminal, release):
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"draft")
        terminal.read_until(colored_draft)
        release.write(b"1")
        release.close()
        terminal.read_until_screen(
            lambda: output_text in "".join(terminal.visible_lines())
        )
        terminal.settle()

        visible = "".join(terminal.visible_lines())
        assert output_text in visible
        assert "draft" in visible


def test_ansi_colored_shell_output_keeps_following_lines_aligned():
    with _command_terminal(rows=8, columns=40) as terminal:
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


@pytest.mark.parametrize("terminator", ["\x07", "\x1b\\"])
@pytest.mark.parametrize("label", ["", "bc"])
def test_link_layout_counts_only_label_and_preserves_controls(
    terminator, label
):
    opening = f"\x1b]8;;https://example.com/long-target{terminator}"
    closing = f"\x1b]8;;{terminator}"
    text = f"a{opening}{label}{closing}de"
    if label:
        assert _screen_position(text, 3, 0) == (1, 2)
        assert _visual_lines(text, 3) == [f"a{opening}bc{closing}", "de"]
    else:
        assert _screen_position(text, 3, 0) == (0, 3)
        assert _visual_lines(text, 3) == [f"a{opening}{closing}de"]


@pytest.mark.parametrize("syntax", ["file-ref", "url-ref", "markdown", "plain"])
@pytest.mark.parametrize("columns", [10, 18, 19, 20, 80])
@pytest.mark.parametrize("fragmented", [False, True])
def test_streamed_links_preserve_text_and_draft(syntax, columns, fragmented):
    target = "https://example.com/" + "long-target/" * 8
    if syntax == "file-ref":
        link = '<ref type="file" path="clive/tools/server.py">file.py</ref>'
    elif syntax == "url-ref":
        link = f'<ref type="url" href="{target}">file.py</ref>'
    elif syntax == "markdown":
        link = f"[file.py]({target})"
    else:
        link = "file.py"
    text = f"<response>Before {link} end.\n- {link} tail.</response>"
    fragments = list(text) if fragmented else [text]
    release_read, release_write = os.pipe()
    events_read, events_write = os.pipe()
    program = f"""
import os
from clive.session.rendering import XmlTerminalFilter
from clive.terminal.input import raw_terminal_input
from tests.terminal.fixtures import renderer_for
import sys
from clive.worker_thread import Shutdown

shutdown = Shutdown()
renderer = renderer_for(sys.stdout, shutdown, 1)
try:
    with raw_terminal_input():
        renderer.start_editing("\\x1b[48;2;24;24;24m")
        renderer.render("draft", 5)
        with XmlTerminalFilter(True, "one-dark", stream=renderer) as output:
            for fragment in {fragments!r}:
                output.feed(fragment)
                renderer.flush()
        renderer.flush()
        os.write({events_write}, b"1")
        os.read({release_read}, 1)
        renderer.close()
finally:
    shutdown.close()
"""
    terminal = PtyProcess(
        program, rows=8, columns=columns, pass_fds=(release_read, events_write)
    )
    os.close(release_read)
    os.close(events_write)
    try:
        _read_event(events_read, b"1")
        lines = ["Before file.py end.", "- file.py tail.", "draft"]
        if columns == 10:
            lines = ["Before fil", "e.py end.", "- file.py", "tail.", "draft"]
        elif columns == 18:
            lines = ["Before file.py end", ".", "- file.py tail.", "draft"]
        draft_row = len(lines) - 1
        _assert_frame(
            terminal, lines, dark_rows={draft_row}, cursor=(5, draft_row)
        )
        if syntax != "plain":
            assert b"\x1b]8;;" in terminal.output
            assert b"\x1b]8;;\x1b\\" in terminal.output
        os.write(release_write, b"1")
        assert terminal.wait() == 0
    finally:
        os.close(release_write)
        os.close(events_read)
        terminal.close()


def test_streamed_xml_output_keeps_color_while_editor_is_active():
    with _gated_terminal(_colored_xml_editor_program, rows=8, columns=40) as (
        terminal,
        release,
    ):
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"question")
        terminal.read_until(b"question")
        release.write(b"1")
        terminal.read_until(b"COLOR")
        terminal.settle()

        row = terminal.row_containing("COLOR")
        start = terminal.visible_lines()[row].index("COLOR")
        assert [
            terminal.screen.buffer[row][column].fg
            for column in range(start, start + len("COLOR"))
        ] == ["123456"] * len("COLOR")

        terminal.write(b"\x15/exit\r")
        assert terminal.wait() == 0


def test_long_shell_output_scrolls_without_diagonal_indentation():
    with _command_terminal(rows=8, columns=50) as terminal:
        terminal.read_until(EDITING_STARTED)
        terminal.write(b"!seq 1 40\r")
        terminal.read_until(b"Command output written")
        terminal.settle()

        lines = [line for line in terminal.visible_lines() if line]
        numeric_lines = [line for line in lines if line.isdecimal()]
        assert numeric_lines
        assert numeric_lines[-1] == "40"
        assert all(line == line.lstrip() for line in lines)


def test_draft_remains_editable_during_long_shell_output():
    # The command echo includes this path. tmp_path is long enough to wrap
    # the echo past the 8-row screen and contains the word "draft".
    fifo_directory = tempfile.TemporaryDirectory()
    release_path = Path(fifo_directory.name) / "release"
    os.mkfifo(release_path)
    release = os.open(release_path, os.O_RDWR | os.O_NONBLOCK)
    terminal = PtyProcess(_command_session_program(), rows=8, columns=50)
    command = (
        "!for i in {1..5}; do echo ROW-$i; done; "
        f"read -t 5 token < {shlex.quote(str(release_path))} && "
        "for i in {6..40}; do echo ROW-$i; done\r"
    ).encode()
    colored_draft = ENTRY_BACKGROUND + b"draft"
    try:
        terminal.read_until(EDITING_STARTED)
        terminal.write(command)
        terminal.read_until(b"ROW-5")
        terminal.write(b"draft")
        terminal.read_until(colored_draft)
        # The command cannot finish before the draft is rendered.
        os.write(release, b"continue\n")
        terminal.read_until(b"ROW-40")
        terminal.read_until(b"Command output written")
        terminal.read_until_screen(
            lambda: (
                terminal.output.endswith(SYNCHRONIZED_OUTPUT_END)
                and terminal.visible_lines()[terminal.screen.cursor.y]
                == "· draft"
                and terminal.screen.cursor.x == 7
            )
        )

        row = terminal.row_containing("draft")
        assert terminal.backgrounds(row, 0, 50) == [ENTRY_BACKGROUND_COLOR] * 50
        output_lines = [
            line for line in terminal.visible_lines() if line.startswith("ROW-")
        ]
        assert output_lines
        assert all(line == line.lstrip() for line in output_lines)
        assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == (7, row)
    finally:
        os.close(release)
        terminal.close()
        fifo_directory.cleanup()


def test_control_c_interrupts_local_shell_command_and_keeps_draft():
    command = b"!printf 'START\\n'; sleep 30; printf 'END\\n'\r"
    with _command_terminal(rows=8, columns=50) as terminal:
        terminal.read_until(EDITING_STARTED)
        terminal.write(command)
        terminal.read_until(b"START")
        terminal.write(b"draft")
        terminal.read_until(b"draft\x1b[0m")

        terminal.write(b"\x03")
        terminal.read_until(b"Command output written")
        terminal.read_until_screen(
            lambda: (
                terminal.output.endswith(SYNCHRONIZED_OUTPUT_END)
                and terminal.visible_lines()[terminal.screen.cursor.y]
                == "· draft"
            )
        )

        lines = terminal.visible_lines()
        assert "END" not in lines
        assert "· draft" in lines
        terminal.write(b"\x15/exit\r")
        assert terminal.wait() == 0


def test_control_d_exits_and_interrupts_local_shell_command():
    command = b"!printf 'START\\n'; sleep 30; printf 'END\\n'\r"
    with _command_terminal(rows=8, columns=50) as terminal:
        terminal.read_until(EDITING_STARTED)
        terminal.write(command)
        terminal.read_until(b"START")

        terminal.write(b"\x04")
        assert terminal.wait() == 0

        lines = terminal.visible_lines()
        assert "END" not in lines


def test_resize_reflows_editor_without_losing_text_or_background():
    text = b"abcdefghijklmnopqr"
    with _editor_terminal(rows=6, columns=20) as terminal:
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


def _editor_terminal(*, history=(), **dimensions):
    return PtyProcess(EDITOR_PROGRAM.format(history=history), **dimensions)


def _command_terminal(*, quiet=True, **dimensions):
    return PtyProcess(_command_session_program(quiet=quiet), **dimensions)


def _run_editor(keys, *, history=()):
    with _editor_terminal(history=history) as terminal:
        terminal.read_until(EDITING_STARTED)
        terminal.write(keys)
        return_code = terminal.wait()
        return return_code, bytes(terminal.output)


def _assert_reverse_search_display(
    keys, expected, *, history, colored_match=None
):
    with _editor_terminal(history=history) as terminal:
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
            assert terminal.foregrounds(row, start, end) == ["56b6c2"] * len(
                colored_match
            )


def _streaming_session_program(release_descriptor, *, waiting=False):
    return f"""
import io
import tempfile
from pathlib import Path

from clive.configuration import load_config
from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.loop import AiSession
from clive.session.loop import run_session
from tests.terminal.fixtures import interactive_owners
from clive.session.loop import SessionTimeouts


class Auth:
    is_authenticated = True
    billing_mode = None


class Model:
    auth = Auth()
    provider = "test"
    model = "test"
    reasoning_effort = None
    supports_ephemeral_tail = False
    supports_cache_upgrade = False

    def model_names(self):
        return ()

    def __init__(self):
        self.inputs = []

    def stream_response(self, input_items, cancel=None, *, instructions=None):
        self.inputs.append(input_items)
        number = len(self.inputs)

        def stream():
            if number == 1:
                # The space ends FIRST, so it displays before the stream
                # blocks; a word still open could grow into a reference.
                yield {{"type": "text", "text": "FIRST "}}
                import os
                os.read({release_descriptor}, 1)
                yield {{"type": "text", "text": "SECOND"}}
                text = "FIRST SECOND"
            else:
                yield {{"type": "text", "text": "THIRD"}}
                text = "THIRD"
            yield {{"type": "content_end"}}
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
    with load_config(None) as conf:
        timeouts = SessionTimeouts.from_config(conf.timeouts)
        waiting_config = conf.display.waiting if {waiting!r} else None
    with (
        (session_directory / "prefix.log").open("w+b") as prefix_log,
        interactive_owners(session_directory, conf) as (owner, options),
    ):
        run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            session_directory,
            ai_sessions=[AiSession(
                "primary", model,
                ConversationHistory(
                    HistoryStore(session_directory / "conversation.jsonl")
                ),
                primary=True, owner=owner,
            )],
            quiet=True,
            color=True,
            show_waiting={waiting!r}, waiting_config=waiting_config,
            max_shell_output_bytes=10000,
            max_background_jobs=8,
            timeouts=timeouts, **options,
        )
    print(f"REQUESTS={{len(model.inputs)}}")
"""


def _command_session_program(*, quiet=True):
    return f"""
import io
import tempfile
import threading
from pathlib import Path

from clive.configuration import load_config
from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.loop import AiSession
from clive.session.loop import run_session
from tests.terminal.fixtures import interactive_owners
from clive.session.loop import SessionTimeouts


class Auth:
    is_authenticated = True
    billing_mode = None


class Model:
    auth = Auth()
    provider = "test"
    model = "test"
    reasoning_effort = None
    supports_ephemeral_tail = False
    supports_cache_upgrade = False

    def model_names(self):
        return ()

    def stream_response(self, input_items, cancel=None, *, instructions=None):
        raise AssertionError("shell command must not call the model")


restore_events = []


class TerminalStateLog:
    def capture(self, event):
        renderer_is_alive = any(
            thread.name == "terminal-renderer" and thread.is_alive()
            for thread in threading.enumerate()
        )
        if renderer_is_alive:
            raise AssertionError("renderer survived until terminal restoration")
        restore_events.append(event)


with tempfile.TemporaryDirectory() as directory:
    session_directory = Path(directory)
    with load_config(None) as conf:
        timeouts = SessionTimeouts.from_config(conf.timeouts)
    with (
        (session_directory / "prefix.log").open("w+b") as prefix_log,
        interactive_owners(session_directory, conf) as (owner, options),
    ):
        run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            session_directory,
            ai_sessions=[AiSession(
                "primary", Model(),
                ConversationHistory(
                    HistoryStore(session_directory / "conversation.jsonl")
                ),
                primary=True, owner=owner,
            )],
            quiet={quiet!r},
            color=True,
            show_waiting=False,
            terminal_state_log=TerminalStateLog(),
            max_shell_output_bytes=10000,
            max_background_jobs=8,
            timeouts=timeouts, **options,
    )
    assert restore_events == ["exit-before-restore"]
"""


def _colored_xml_editor_program(release_descriptor):
    return f"""
import os
import threading

from clive.session.rendering import XmlTerminalFilter
from tests.terminal.fixtures import editing_terminal

with editing_terminal("") as (editor, renderer):
    def write_output():
        os.read({release_descriptor}, 1)
        with XmlTerminalFilter(True, "one-dark", stream=renderer) as output:
            output.feed(
                '<response><span color="#123456">COLOR</span></response>'
            )
        renderer.flush()

    writer = threading.Thread(target=write_output)
    writer.start()
    try:
        assert editor.read().text == "/exit"
    finally:
        writer.join(timeout=1)
        assert not writer.is_alive()
"""


def _restart_command_session_program():
    return """
import io
import tempfile
from pathlib import Path

from clive.configuration import load_config
from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.loop import AiSession
from clive.session.loop import run_session
from tests.terminal.fixtures import interactive_owners
from clive.session.loop import RestartRequested
from clive.session.loop import SessionTimeouts


class Auth:
    is_authenticated = True
    billing_mode = None


class Model:
    auth = Auth()
    provider = "test"
    model = "test"
    reasoning_effort = None
    supports_ephemeral_tail = False
    supports_cache_upgrade = False

    def model_names(self):
        return ()

    def stream_response(self, input_items, cancel=None, *, instructions=None):
        raise AssertionError("restart must not call the model")


with tempfile.TemporaryDirectory() as directory:
    session_directory = Path(directory)
    prefix_path = session_directory / "prefix.log"
    prefix_path.write_text("<response>**recent journal**</response>\\n")
    with load_config(None) as conf:
        timeouts = SessionTimeouts.from_config(conf.timeouts)
    redraw = False
    for _attempt in range(2):
        with (
            prefix_path.open("a+b") as log,
            interactive_owners(session_directory, conf) as (owner, options),
        ):
            try:
                run_session(
                    io.StringIO(),
                    log,
                    io.StringIO(),
                    session_directory,
                    ai_sessions=[AiSession(
                        "primary", Model(),
                        ConversationHistory(
                            HistoryStore(
                                session_directory / "conversation.jsonl"
                            )
                        ),
                        primary=True, owner=owner,
                    )],
                    quiet=True,
                    color=True,
                    show_waiting=False,
                    max_shell_output_bytes=10000,
                    max_background_jobs=8,
                    redraw_journal=redraw,
                    timeouts=timeouts, **options,
                )
            except RestartRequested as restart:
                redraw = restart.repaint
                continue
            break
"""


def _slow_journal_replay_program():
    return """
import time

from tests.terminal.fixtures import renderer_for
import sys
from clive.worker_thread import Shutdown


def replay(stream):
    time.sleep(0.3)
    stream.write("slow replay")


shutdown = Shutdown()
renderer = renderer_for(sys.stdout, shutdown, 0.1, journal_replay=replay)
renderer.redraw_journal()
renderer.close()
shutdown.close()
print("REPLAY FINISHED", flush=True)
"""


def _table_stream_session_program(release_descriptor):
    return f"""
import io
import os
import tempfile
from pathlib import Path

from clive.configuration import load_config
from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.loop import AiSession
from clive.session.loop import run_session
from tests.terminal.fixtures import interactive_owners
from clive.session.loop import SessionTimeouts


class Auth:
    is_authenticated = True
    billing_mode = None


class Model:
    auth = Auth()
    provider = "test"
    model = "test"
    reasoning_effort = None
    supports_ephemeral_tail = False
    supports_cache_upgrade = False

    def model_names(self):
        return ()

    def stream_response(self, input_items, cancel=None, *, instructions=None):
        def stream():
            text = "| Name | Count |\\n| --- | --: |\\n"
            yield {{"type": "text", "text": text}}
            parts = [
                "| alpha | 2 |\\n",
                "| beta | 3 |\\n",
                None,
            ]
            for part in parts:
                os.read({release_descriptor}, 1)
                if part is None:
                    yield {{"type": "content_end"}}
                else:
                    text += part
                    yield {{"type": "text", "text": part}}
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
    with load_config(None) as conf:
        timeouts = SessionTimeouts.from_config(conf.timeouts)
    with (
        (session_directory / "prefix.log").open("w+b") as prefix_log,
        interactive_owners(session_directory, conf) as (owner, options),
    ):
        run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            session_directory,
            ai_sessions=[AiSession(
                "primary", Model(),
                ConversationHistory(
                    HistoryStore(session_directory / "conversation.jsonl")
                ),
                primary=True, owner=owner,
            )],
            quiet=True,
            color=True,
            show_waiting=False,
            max_shell_output_bytes=10000,
            max_background_jobs=8,
            timeouts=timeouts, **options,
        )
"""


def _character_stream_session_program(release_descriptor):
    return f"""
import io
import os
import tempfile
from pathlib import Path

from clive.configuration import load_config
from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.loop import AiSession
from clive.session.loop import run_session
from tests.terminal.fixtures import interactive_owners
from clive.session.loop import SessionTimeouts


class Auth:
    is_authenticated = True
    billing_mode = None


class Model:
    auth = Auth()
    provider = "test"
    model = "test"
    reasoning_effort = None
    supports_ephemeral_tail = False
    supports_cache_upgrade = False

    def model_names(self):
        return ()

    def stream_response(self, input_items, cancel=None, *, instructions=None):
        def stream():
            # Each delta ends its word so it displays as soon as it
            # arrives; an open word could still grow into a reference.
            for character in "ABCDEFGHIJ":
                os.read({release_descriptor}, 1)
                yield {{"type": "text", "text": character + " "}}
            yield {{"type": "content_end"}}
            text = "A B C D E F G H I J "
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
    with load_config(None) as conf:
        timeouts = SessionTimeouts.from_config(conf.timeouts)
    with (
        (session_directory / "prefix.log").open("w+b") as prefix_log,
        interactive_owners(session_directory, conf) as (owner, options),
    ):
        run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            session_directory,
            ai_sessions=[AiSession(
                "primary", Model(),
                ConversationHistory(
                    HistoryStore(session_directory / "conversation.jsonl")
                ),
                primary=True, owner=owner,
            )],
            quiet=True,
            color=True,
            show_waiting=False,
            max_shell_output_bytes=10000,
            max_background_jobs=8,
            timeouts=timeouts, **options,
        )
"""


def _frame_controlled_session_program(release_descriptor, events_descriptor):
    return f"""
import io
import os
import tempfile
from pathlib import Path

from clive.configuration import load_config
from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.loop import AiSession
from clive.session.loop import run_session
from tests.terminal.fixtures import interactive_owners
from clive.session.loop import SessionTimeouts


class Auth:
    is_authenticated = True
    billing_mode = None


class Model:
    auth = Auth()
    provider = "test"
    model = "test"
    reasoning_effort = None
    supports_ephemeral_tail = False
    supports_cache_upgrade = False

    def model_names(self):
        return ()

    def __init__(self):
        self.turn = 0

    def stream_response(self, input_items, cancel=None, *, instructions=None):
        self.turn += 1
        turn = self.turn
        response_text = "ABC" if turn == 1 else "DE"

        def stream():
            os.write({events_descriptor}, f"S{{turn}}".encode())
            # Each delta ends its word so it displays as soon as it
            # arrives; an open word could still grow into a reference.
            for character in response_text:
                os.read({release_descriptor}, 1)
                yield {{"type": "text", "text": character + " "}}
            yield {{"type": "content_end"}}
            text = "".join(character + " " for character in response_text)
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
    with load_config(None) as conf:
        timeouts = SessionTimeouts.from_config(conf.timeouts)
    with (
        (session_directory / "prefix.log").open("w+b") as prefix_log,
        interactive_owners(session_directory, conf) as (owner, options),
    ):
        run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            session_directory,
            ai_sessions=[AiSession(
                "primary", Model(),
                ConversationHistory(
                    HistoryStore(session_directory / "conversation.jsonl")
                ),
                primary=True, owner=owner,
            )],
            quiet=True,
            color=True,
            show_waiting=False,
            max_shell_output_bytes=10000,
            max_background_jobs=8,
            timeouts=timeouts, **options,
        )
"""


def _renderer_output_program(release_descriptor, output_text):
    return f"""
import os
import threading

from tests.terminal.fixtures import editing_terminal


def write_output():
    os.read({release_descriptor}, 1)
    renderer.write({output_text!r})
    renderer.write("\\x1b[0m")
    renderer.flush()


prompt = "\\x01\\x1b[48;2;24;24;24m\\x02"
with editing_terminal(prompt) as (editor, renderer):
    writer = threading.Thread(target=write_output)
    writer.start()
    submission = editor.read()
    renderer.commit_submission(submission)
    writer.join()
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

from clive.configuration import load_config
from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.loop import AiSession
from clive.session.loop import run_session
from tests.terminal.fixtures import interactive_owners
from clive.session.loop import SessionTimeouts


class Auth:
    is_authenticated = True
    billing_mode = None


class Model:
    auth = Auth()
    provider = "test"
    model = "test"
    reasoning_effort = None
    supports_ephemeral_tail = False
    supports_cache_upgrade = False

    def model_names(self):
        return ()

    def stream_response(self, input_items, cancel=None, *, instructions=None):
        def stream():
            os.write({started_descriptor}, b"1")
            os.read({release_descriptor}, 1)
            text = "done"
            yield {{"type": "text", "text": text}}
            yield {{"type": "content_end"}}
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
        timeouts = SessionTimeouts.from_config(conf.timeouts)
    with (
        (session_directory / "prefix.log").open("w+b") as prefix_log,
        interactive_owners(session_directory, conf) as (owner, options),
    ):
        run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            session_directory,
            ai_sessions=[AiSession(
                "primary", Model(),
                ConversationHistory(
                    HistoryStore(session_directory / "conversation.jsonl")
                ),
                primary=True, owner=owner,
            )],
            quiet=True,
            color=True,
            show_waiting=False,
            max_shell_output_bytes=10000,
            max_background_jobs=8,
            waiting_config=waiting_config,
            timeouts=timeouts, **options,
        )
"""


def _run_editor_with_output(initial_text):
    def program(descriptor):
        return EDITOR_WITH_OUTPUT_PROGRAM.format(release_descriptor=descriptor)

    colored_draft = (
        ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + initial_text
    )
    with _gated_terminal(program) as (terminal, release):
        terminal.read_until(EDITING_STARTED)
        terminal.write(initial_text)
        terminal.read_until(initial_text)
        before_release = len(terminal.output)
        release.write(b"1")
        release.close()
        terminal.read_until(colored_draft, after=before_release)
        terminal.write(b" done\r")
        return_code = terminal.wait()
        return return_code, bytes(terminal.output)


def _test_renderer(
    monkeypatch, stream, shutdown, *, operation_timeout_seconds=1
):
    monkeypatch.setattr(curses, "setupterm", lambda **_arguments: None)
    return renderer_for(stream, shutdown, operation_timeout_seconds)


def test_renderer_shutdown_drains_accepted_commands(monkeypatch):
    shutdown = Shutdown()
    with tempfile.TemporaryFile() as stream:
        renderer = _test_renderer(monkeypatch, stream, shutdown)

        renderer.write("accepted before shutdown")
        shutdown.close()

        assert not renderer.is_alive()
        stream.seek(0)
        assert b"accepted before shutdown" in stream.read()


def test_renderer_serializes_opaque_command_output(monkeypatch):
    shutdown = Shutdown()
    with tempfile.TemporaryFile() as stream:
        renderer = _test_renderer(monkeypatch, stream, shutdown)

        renderer.write_command_output(b"first\nsecond\n")
        shutdown.close()

        stream.seek(0)
        assert b"first\nsecond\n" in stream.read()


def test_renderer_cannot_start_after_shutdown(monkeypatch):
    shutdown = Shutdown()
    shutdown.begin()
    with tempfile.TemporaryFile() as stream:
        renderer = _test_renderer(monkeypatch, stream, shutdown)

        with pytest.raises(ValueError, match="shutdown has already begun"):
            renderer.start()


def test_renderer_failure_wakes_waiter_and_is_archived(monkeypatch):
    shutdown = Shutdown()
    with tempfile.TemporaryFile() as stream:
        renderer = _test_renderer(monkeypatch, stream, shutdown)
        failure = RuntimeError("render failed")

        def fail(_command):
            raise failure

        monkeypatch.setattr(renderer, "_execute", fail)

        with pytest.raises(RuntimeError, match="render failed"):
            renderer.flush()

        assert renderer.wait_finished(1)
        assert shutdown.failures() == [("terminal-renderer", failure)]
        with pytest.raises(RuntimeError, match="render failed"):
            renderer.close()


def test_renderer_write_failure_wakes_journal_redraw(monkeypatch, tmp_path):
    start = threading.Event()

    def wait_for_commands(**_arguments):
        assert start.wait(timeout=5)

    monkeypatch.setattr(curses, "setupterm", wait_for_commands)
    path = tmp_path / "read-only-output"
    path.touch()
    with path.open("rb") as stream, Shutdown() as shutdown:
        renderer = renderer_for(stream, shutdown, 1)
        errors = []

        def redraw():
            try:
                renderer.redraw_journal()
            except OSError as error:
                errors.append(error)

        renderer.write("write to read-only output")
        caller = threading.Thread(target=redraw, daemon=True)
        caller.start()
        completion = None
        try:
            commands = renderer._commands
            with commands.not_empty:
                assert commands.not_empty.wait_for(
                    lambda: len(commands.queue) == 2, timeout=5
                )
                completion = commands.queue[-1][-1]
            start.set()
            assert renderer.wait_finished(timeout=5)
            caller.join(timeout=1)
            assert not caller.is_alive(), "renderer left journal redraw waiting"
            assert errors == [renderer.failure()]
        finally:
            start.set()
            if completion is not None:
                completion.set()
            caller.join(timeout=1)


def test_unstarted_renderer_close_is_idempotent(monkeypatch):
    shutdown = Shutdown()
    with tempfile.TemporaryFile() as stream:
        renderer = _test_renderer(monkeypatch, stream, shutdown)

        renderer.close()
        renderer.close()

        with pytest.raises(ValueError, match="renderer is closed"):
            renderer.write("too late")


def test_renderer_close_is_bounded_while_command_is_blocked(monkeypatch):
    shutdown = Shutdown()
    entered = threading.Event()
    release = threading.Event()
    with tempfile.TemporaryFile() as stream:
        renderer = _test_renderer(
            monkeypatch, stream, shutdown, operation_timeout_seconds=0.01
        )
        execute = renderer._execute

        def block_write(command):
            if command[0] == renderer._write_output:
                entered.set()
                release.wait(timeout=1)
            return execute(command)

        monkeypatch.setattr(renderer, "_execute", block_write)
        renderer.write("blocked")
        assert entered.wait(timeout=1)

        renderer.close()
        assert renderer.is_alive()
        release.set()
        renderer.close()
        assert renderer.wait_finished(timeout=1)
