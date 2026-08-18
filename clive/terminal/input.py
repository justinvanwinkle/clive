import curses
import logging
import os
import queue
import re
import select
import shutil
import signal
import sys
import termios
import threading
import time
import tty
import unicodedata
from contextlib import contextmanager

from clive.constants import BACKSPACE
from clive.constants import CTRL_C
from clive.constants import CTRL_D
from clive.constants import CTRL_R
from clive.constants import CTRL_Z
from clive.constants import CYAN
from clive.constants import DELETE_BACKWARD
from clive.constants import EOF_KEY
from clive.constants import ESCAPE
from clive.constants import ESCAPE_KEY
from clive.constants import REDRAW_TERMINAL
from clive.session.history import history_values

log = logging.getLogger(__name__)

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_MAX_OUTPUT_BATCH_CHARS = 4096
_SYNCHRONIZED_OUTPUT_START = "\x1b[?2026h"
_SYNCHRONIZED_OUTPUT_END = "\x1b[?2026l"
_REVERSE_SEARCH_PREFIX = "(reverse-search) "
_REVERSE_SEARCH_NO_MATCH = "[no match]"
_REVERSE_SEARCH_MATCH_START = f"\x1b[{CYAN}m"
_REVERSE_SEARCH_MATCH_END = "\x1b[39m"


class InputStopped(Exception):
    pass


@contextmanager
def raw_terminal_input():
    terminal_input = RawTerminalInput(sys.stdin.fileno())
    with terminal_input:
        yield terminal_input


class RawTerminalInput:
    """Own the terminal settings needed to leave and re-enter raw mode."""

    def __init__(self, descriptor):
        self._descriptor = descriptor
        self._previous_settings = None

    def __enter__(self):
        self._previous_settings = termios.tcgetattr(self._descriptor)
        tty.setraw(self._descriptor)
        return self

    def __exit__(self, _error_type, _error, _traceback):
        previous_settings = self._previous_settings
        assert previous_settings is not None
        termios.tcsetattr(
            self._descriptor, termios.TCSADRAIN, previous_settings
        )
        self._previous_settings = None
        return False

    def suspend(self):
        previous_settings = self._previous_settings
        if previous_settings is None:
            message = "terminal input mode is not active"
            raise RuntimeError(message)
        termios.tcsetattr(
            self._descriptor, termios.TCSADRAIN, previous_settings
        )
        try:
            os.kill(0, signal.SIGTSTP)
        finally:
            tty.setraw(self._descriptor)


def read_input(
    prompt,
    renderer=None,
    *,
    defer_submission=False,
    stop=None,
    terminal_input=None,
    interrupt=None,
):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return input(prompt)
    owns_renderer = renderer is None
    if owns_renderer:
        renderer = TerminalRenderer()
    renderer.start()
    try:
        return TerminalEditor(
            prompt,
            renderer,
            defer_submission=defer_submission,
            stop=stop,
            terminal_input=terminal_input,
            interrupt=interrupt,
        ).read()
    finally:
        if owns_renderer:
            renderer.close()


class TerminalRenderer:
    def __init__(
        self,
        stream=None,
        terminal_screen=None,
        waiting=None,
        journal_replay=None,
    ):
        self._stream = stream or sys.stdout
        self._output_filter = getattr(
            self._stream, "terminal_output_filter", None
        )
        self._terminal_screen = terminal_screen
        self._waiting = waiting
        self._journal_replay = journal_replay
        self._descriptor = self._stream.fileno()
        self._commands = queue.Queue()
        self._thread = None
        self._error = None
        self._is_closed = False

    def start(self):
        if self._thread is not None:
            return
        if self._is_closed:
            message = "renderer is closed"
            raise ValueError(message)
        self._thread = threading.Thread(
            target=self._run, name="terminal-renderer", daemon=True
        )
        self._thread.start()
        log.debug("terminal renderer thread started")

    def write(self, text):
        if not isinstance(text, str):
            message = "TerminalRenderer.write() requires str"
            raise TypeError(message)
        self._send(("write", text))
        return len(text)

    def replace_output(self, previous, current):
        self._send(("replace_output", previous, current), wait=True)

    def fileno(self):
        return self._descriptor

    def isatty(self):
        return True

    def flush(self):
        self._send(("flush",), wait=True)

    def close(self):
        if self._is_closed:
            return
        self._send(("close",), wait=True)
        thread = self._thread
        assert thread is not None
        thread.join()
        self._is_closed = True
        log.debug("terminal renderer closed")

    def start_editing(self, prompt):
        self._send(("start_editing", prompt), wait=True)

    def render(self, text, cursor):
        self._send(("render", text, cursor))

    def submit(self, *, defer=False):
        self._send(("submit", defer), wait=True)

    def commit_submission(self):
        self._send(("commit_submission",), wait=True)

    def begin_waiting(self):
        """Show the waiting strip until something is displayed."""
        if self._waiting is not None:
            self._send(("begin_waiting",))

    def end_waiting(self):
        if self._waiting is not None:
            self._send(("end_waiting",))

    def discard_submission(self):
        self._send(("discard_submission",), wait=True)

    def cancel(self):
        self._send(("cancel",), wait=True)

    def clear_screen(self):
        self._send(("clear_screen",), wait=True)

    def suspend(self):
        self._send(("suspend",), wait=True)

    def resume(self):
        self._send(("resume",), wait=True)

    def redraw_journal(self):
        self._send(("redraw_journal",), wait=True)

    def _send(self, command, *, wait=False):
        self.start()
        if self._error is not None:
            raise self._error
        completed = threading.Event() if wait else None
        self._commands.put((*command, completed))
        if completed is not None:
            completed.wait()
            if self._error is not None:
                raise self._error

    def _run(self):
        command = None
        pending = None
        try:
            curses.setupterm(fd=self._descriptor)
            self._prompt = ""
            self._snapshot = ("", 0)
            self._pending_submissions = []
            self._is_editing = False
            self._output_column = 0
            self._output_wrap_pending = False
            self._overlay_cursor_rows = 0
            self._overlay_is_visible = False
            while True:
                command = pending
                if command is None:
                    try:
                        command = self._commands.get(
                            timeout=self._wait_timeout()
                        )
                    except queue.Empty:
                        self._advance_waiting()
                        continue
                command, pending = self._coalesce(command)
                if self._execute(command):
                    return
        except BaseException as error:
            self._error = error
            if command is not None and command[-1] is not None:
                command[-1].set()
            if pending is not None and pending[-1] is not None:
                pending[-1].set()
            self._release_waiters()

    def _begin_waiting(self):
        waiting = self._waiting
        assert waiting is not None
        waiting.begin()
        self._draw_snapshot()

    def _end_waiting(self):
        waiting = self._waiting
        assert waiting is not None
        waiting.end()
        self._draw_snapshot()

    def _wait_timeout(self):
        """How long to block for a command before redrawing.

        Waiting for a command forever is right until a request is in
        flight; then the strip has to advance, and the quiet period has
        to be noticed even while the display sits still.
        """
        if self._waiting is None or not self._waiting.is_armed:
            return None
        return self._waiting.frame_seconds

    def _advance_waiting(self):
        self._write(_SYNCHRONIZED_OUTPUT_START)
        try:
            self._draw_snapshot()
        finally:
            self._write(_SYNCHRONIZED_OUTPUT_END)

    def _coalesce(self, command):
        if command[0] not in {"render", "write"}:
            return command, None
        combined = command
        while True:
            if (
                command[0] == "write"
                and len(combined[1]) >= _MAX_OUTPUT_BATCH_CHARS
            ):
                return combined, None
            try:
                following = self._commands.get_nowait()
            except queue.Empty:
                return combined, None
            if following[0] != command[0]:
                return combined, following
            if command[0] == "render":
                combined = following
            else:
                combined = ("write", combined[1] + following[1], None)

    def _execute(self, command):
        name = command[0]
        if name == "write":
            log.debug(
                "terminal renderer command=write characters=%d", len(command[1])
            )
        elif name == "render":
            log.debug(
                "terminal renderer command=render characters=%d cursor=%d",
                len(command[1]),
                command[2],
            )
        else:
            log.debug("terminal renderer command=%s", name)
        completed = command[-1]
        should_close = False
        self._write(_SYNCHRONIZED_OUTPUT_START)
        try:
            if name == "write":
                self._write_output(command[1])
            elif name == "replace_output":
                self._replace_output(command[1], command[2])
            elif name == "start_editing":
                self._start_editing(command[1])
            elif name == "render":
                self._snapshot = (command[1], command[2])
                self._draw_snapshot()
            elif name == "submit":
                self._submit(command[1])
            elif name == "commit_submission":
                self._commit_submission()
            elif name == "begin_waiting":
                self._begin_waiting()
            elif name == "end_waiting":
                self._end_waiting()
            elif name == "discard_submission":
                self._discard_submission()
            elif name == "cancel":
                self._erase_editor()
                self._stop_editing()
            elif name == "clear_screen":
                self._erase_editor()
                self._write("\x1b[2J\x1b[H")
                self._output_column = 0
                self._output_wrap_pending = False
                self._overlay_cursor_rows = 0
                self._overlay_is_visible = False
                self._draw_snapshot()
            elif name == "suspend":
                self._suspend_editing()
            elif name == "resume":
                self._resume_editing()
            elif name == "redraw_journal":
                self._redraw_journal()
            elif name == "close":
                if self._is_editing:
                    self._erase_editor()
                    self._stop_editing()
                should_close = True
        finally:
            self._write(_SYNCHRONIZED_OUTPUT_END)
        if completed is not None:
            completed.set()
        return should_close

    def _start_editing(self, prompt):
        self._prompt = prompt
        self._snapshot = ("", 0)
        if self._is_editing:
            return
        self._is_editing = True
        self._write("\x1b[>1u\x1b[?2004h")

    def _stop_editing(self):
        self._write("\x1b[?2004l\x1b[<u")
        self._is_editing = False
        self._overlay_is_visible = False

    def _suspend_editing(self):
        if not self._is_editing:
            return
        self._erase_editor()
        self._stop_editing()

    def _resume_editing(self):
        if self._is_editing:
            return
        self._redraw_journal()
        self._is_editing = True
        self._write("\x1b[>1u\x1b[?2004h")
        self._draw_snapshot()

    def _redraw_journal(self):
        if self._journal_replay is None:
            return
        self._write(REDRAW_TERMINAL)
        self._output_column = 0
        self._output_wrap_pending = False
        self._overlay_cursor_rows = 0
        self._overlay_is_visible = False
        self._journal_replay(_RendererOutput(self))

    def _submit(self, defer):
        if defer:
            value = self._snapshot[0]
            self._pending_submissions.append(value)
            self._snapshot = ("", 0)
            self._draw_snapshot()
            return
        self._erase_editor()
        self._write_colored_text(self._snapshot[0])
        self._write("\r\n")
        self._output_column = 0
        self._stop_editing()

    def _commit_submission(self):
        if not self._pending_submissions:
            message = "no pending input to commit"
            raise RuntimeError(message)
        value = self._pending_submissions.pop(0)
        columns = shutil.get_terminal_size().columns
        committed_rows = len(_visual_lines(value, columns))
        self._overlay_cursor_rows = max(
            0, self._overlay_cursor_rows - committed_rows
        )
        self._output_column = 0
        self._overlay_is_visible = True

    def _discard_submission(self):
        if not self._pending_submissions:
            message = "no pending input to discard"
            raise RuntimeError(message)
        self._pending_submissions.pop(0)
        self._snapshot = ("", 0)
        self._draw_snapshot()

    def _write_output(self, text):
        # Anything displayed counts as the response arriving, so the
        # strip needs no separate signal per token: it hides on the
        # first output and returns when output stops.
        if self._waiting is not None:
            self._waiting.note_activity(time.monotonic())
        if self._is_editing:
            self._erase_editor()
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
        self._write(text)
        self._update_output_position(text)
        if self._is_editing:
            if self._output_wrap_pending:
                self._write("\r\n")
                self._output_column = 0
                self._output_wrap_pending = False
            self._draw_snapshot()

    def _replace_output(self, previous, current):
        if not previous:
            self._write_output(current)
            return
        if self._is_editing:
            self._erase_editor()
        columns = shutil.get_terminal_size().columns
        previous_rows = len(_visual_lines(previous, columns))
        self._write("\r")
        if previous_rows > 1:
            self._move_up(previous_rows - 1)
        self._put_cap("ed", b"\x1b[J")
        self._output_column = 0
        self._output_wrap_pending = False
        current = current.replace("\r\n", "\n").replace("\n", "\r\n")
        self._write(current)
        self._update_output_position(current)
        if self._is_editing:
            self._draw_snapshot()

    def _erase_editor(self):
        self._return_to_output_cursor()
        self._put_cap("ed", b"\x1b[J")
        self._overlay_is_visible = False

    def _draw_snapshot(self):
        if not self._is_editing:
            return
        text, cursor = self._snapshot
        self._put_cap("civis", b"\x1b[?25l")
        try:
            self._erase_editor()
            columns = shutil.get_terminal_size().columns
            rows_from_output = 0
            if self._output_column:
                self._write("\r\n")
                rows_from_output = 1
            rows_from_output += self._draw_waiting(columns)
            for value in self._pending_submissions:
                if value:
                    self._write_colored_text(value, columns)
                else:
                    self._write("\x1b[0m")
                    self._put_cap("el", b"\x1b[K")
                self._write("\r\n")
                rows_from_output += len(_visual_lines(value, columns))
            cursor_row = 0
            cursor_column = 0
            if text:
                self._write_colored_text(text, columns)
                end_row, _ = _screen_position(text, columns, 0)
                cursor_row, cursor_column = _screen_position(
                    text[:cursor], columns, 0
                )
                if end_row > cursor_row:
                    self._move_up(end_row - cursor_row)
            else:
                self._write_colored_text("", columns)
            self._write("\r")
            self._move_right(cursor_column)
            self._overlay_cursor_rows = rows_from_output + cursor_row
            self._overlay_is_visible = True
        finally:
            self._put_cap("cnorm", b"\x1b[?25h")

    def _draw_waiting(self, columns):
        """Draw the waiting strip, and report the row it took.

        It sits directly below committed output, which is the line the
        response is about to stream into, so the wait is shown exactly
        where the answer will appear.
        """
        waiting = self._waiting
        if waiting is None:
            return 0
        moment = time.monotonic()
        if not waiting.is_visible(moment):
            return 0
        # Clear the row to the terminal's own background first: it may
        # still carry the editor background from an earlier draw, which
        # would otherwise show through wherever the packet is absent.
        self._write("\x1b[0m")
        self._put_cap("el", b"\x1b[K")
        self._write(waiting.row(time.time(), columns))
        self._write("\x1b[0m\r\n")
        return 1

    def _write_colored_text(self, text, columns=None):
        if columns is None:
            columns = shutil.get_terminal_size().columns
        lines = _visual_lines(text, columns)
        for index, line in enumerate(lines):
            self._write(self._prompt)
            self._put_cap("el", b"\x1b[K")
            self._write(self._prompt)
            self._write(line)
            self._write("\x1b[0m")
            if index < len(lines) - 1:
                self._write("\r\n")

    def _return_to_output_cursor(self):
        if not self._overlay_is_visible:
            return
        if self._overlay_cursor_rows:
            self._move_up(self._overlay_cursor_rows)
        self._write("\r")
        self._move_right(self._output_column)

    def _update_output_position(self, text):
        if "\x1b[H" in text or "\x1b[f" in text:
            self._output_column = 0
        columns = shutil.get_terminal_size().columns
        visible = _ANSI_ESCAPE.sub("", text)
        for character in visible:
            if character in {"\n", "\r"}:
                self._output_column = 0
                self._output_wrap_pending = False
                continue
            if character == "\b":
                self._output_column = max(0, self._output_column - 1)
                self._output_wrap_pending = False
                continue
            if self._output_wrap_pending:
                self._output_column = 0
                self._output_wrap_pending = False
            if character == "\t":
                self._output_column += 8 - self._output_column % 8
            else:
                width = _character_width(character)
                if self._output_column + width > columns:
                    self._output_column = 0
                self._output_column += width
                if self._output_column == columns:
                    self._output_column = columns - 1
                    self._output_wrap_pending = True

    def _put_cap(self, name, fallback):
        capability = curses.tigetstr(name) or fallback
        self._write(capability)

    def _move_up(self, lines):
        capability = curses.tigetstr("cuu")
        if capability is not None:
            self._write(curses.tparm(capability, lines))
            return
        for _ in range(lines):
            self._put_cap("cuu1", b"\x1b[A")

    def _move_right(self, columns):
        if not columns:
            return
        capability = curses.tigetstr("cuf")
        if capability is not None:
            self._write(curses.tparm(capability, columns))
            return
        for _ in range(columns):
            self._put_cap("cuf1", b"\x1b[C")

    def _write(self, value):
        data = value.encode() if isinstance(value, str) else value
        if self._output_filter is not None:
            data = self._output_filter.feed(data)
        if self._terminal_screen is not None:
            self._terminal_screen.feed(data)
        if data:
            os.write(self._descriptor, data)

    def _release_waiters(self):
        while True:
            try:
                command = self._commands.get_nowait()
            except queue.Empty:
                return
            if command[-1] is not None:
                command[-1].set()


class _RendererOutput:
    """Let journal rendering write directly from the renderer thread."""

    def __init__(self, renderer):
        self._renderer = renderer

    def write(self, text):
        self._renderer._write_output(text)
        return len(text)

    def replace_output(self, previous, current):
        self._renderer._replace_output(previous, current)

    def flush(self):
        pass

    def fileno(self):
        return self._renderer.fileno()

    def isatty(self):
        return True


class TerminalEditor:
    def __init__(
        self,
        prompt,
        renderer,
        *,
        defer_submission,
        stop,
        terminal_input,
        interrupt=None,
    ):
        self._prompt = prompt.replace("\x01", "").replace("\x02", "")
        self._renderer = renderer
        self._characters = []
        self._cursor = 0
        self._history_index = len(history_values())
        self._draft = ""
        self._is_pasting = False
        self._editing_finished = False
        self._defer_submission = defer_submission
        self._stop = stop
        self._terminal_input = terminal_input
        self._interrupt = interrupt
        self._kill_buffer = ""
        self._reverse_search_query = None
        self._reverse_search_index = len(history_values())
        self._reverse_search_has_match = False

    def _abandon_request(self):
        """Spend the keypress on a request in flight, if there is one.

        The editor keeps its draft either way, so abandoning a response
        never costs the user the line they were composing.
        """
        return self._interrupt is not None and self._interrupt()

    def read(self):
        if self._terminal_input is not None:
            return self._read(self._terminal_input)
        with raw_terminal_input() as terminal_input:
            return self._read(terminal_input)

    def _read(self, terminal_input):
        input_descriptor = sys.stdin.fileno()
        try:
            self._renderer.start_editing(self._prompt)
            self._render()
            while True:
                key = self._read_key(input_descriptor)
                result = self._handle_key(key, terminal_input)
                if result is not None:
                    return result
        finally:
            if not self._editing_finished:
                self._renderer.cancel()

    def _read_key(self, descriptor):
        if self._stop is not None:
            while True:
                if self._stop.is_set():
                    return "STOP"
                readable, _, _ = select.select([descriptor], [], [], 0.05)
                if readable:
                    break
        character = os.read(descriptor, 1)
        if not character:
            return EOF_KEY
        if character != ESCAPE.encode():
            return _decode_character(descriptor, character)
        sequence = _read_escape_sequence(descriptor)
        return {
            b"[200~": "PASTE_START",
            b"[201~": "PASTE_END",
            b"[13;2u": "SHIFT_RETURN",
            b"[27;2;13~": "SHIFT_RETURN",
            b"\r": "SHIFT_RETURN",
            b"[A": "UP",
            b"[B": "DOWN",
            b"[C": "RIGHT",
            b"[D": "LEFT",
            b"[H": "HOME",
            b"[F": "END",
            b"[3~": "DELETE",
        }.get(sequence, _decode_extended_key(sequence))

    def _handle_key(self, key, terminal_input):
        if key == "STOP":
            self._cancel()
            raise InputStopped
        if key == "PASTE_START":
            self._is_pasting = True
            return None
        if key == "PASTE_END":
            self._is_pasting = False
            self._render()
            return None
        if key == CTRL_R and not self._is_pasting:
            self._reverse_search()
            return None
        if self._reverse_search_query is not None:
            if key in {BACKSPACE, DELETE_BACKWARD}:
                self._reverse_search_query = self._reverse_search_query[:-1]
                if not self._show_reverse_search_match(len(history_values())):
                    self._show_reverse_search_query()
                return None
            is_text = (
                isinstance(key, str)
                and len(key) == 1
                and (key.isprintable() or key == "\t")
            )
            if is_text:
                self._reverse_search_query += key
                found = self._show_reverse_search_match(
                    self._reverse_search_index + 1
                )
                if not found:
                    self._show_reverse_search_query()
                return None
            self._reverse_search_query = None
        if key == "SHIFT_RETURN":
            self._insert("\n")
            return None
        if key == "\n":
            self._insert("\n", render=not self._is_pasting)
            return None
        if key == "\r":
            if self._is_pasting:
                self._insert("\n", render=False)
                return None
            return self._submit()
        if key == CTRL_Z and not self._is_pasting:
            self._renderer.suspend()
            try:
                terminal_input.suspend()
            finally:
                self._renderer.resume()
            return None
        if key == CTRL_C:
            if self._abandon_request():
                return None
            self._characters.clear()
            self._cursor = 0
            self._history_index = len(history_values())
            self._draft = ""
            self._render()
            return None
        if key == ESCAPE_KEY:
            if self._abandon_request():
                return None
            self._cancel()
            raise KeyboardInterrupt
        if key in {CTRL_D, EOF_KEY}:
            if not self._characters:
                self._cancel()
                raise EOFError
            self._delete_at_cursor()
            return None
        if key in {BACKSPACE, DELETE_BACKWARD}:
            self._delete_before_cursor()
            return None
        if key == "DELETE":
            self._delete_at_cursor()
            return None
        if key == "LEFT":
            self._cursor = max(0, self._cursor - 1)
            self._render()
            return None
        if key == "RIGHT":
            self._cursor = min(len(self._characters), self._cursor + 1)
            self._render()
            return None
        if key == "UP":
            self._move_history(-1)
            return None
        if key == "DOWN":
            self._move_history(1)
            return None
        if key == "\x02":
            self._cursor = max(0, self._cursor - 1)
            self._render()
            return None
        if key == "\x06":
            self._cursor = min(len(self._characters), self._cursor + 1)
            self._render()
            return None
        if key == "\x10":
            self._move_history(-1)
            return None
        if key == "\x0e":
            self._move_history(1)
            return None
        if key in {"HOME", "\x01"}:
            self._cursor = 0
            self._render()
            return None
        if key in {"END", "\x05"}:
            self._cursor = len(self._characters)
            self._render()
            return None
        if key == "\x0b":
            self._kill(self._cursor, len(self._characters))
            self._render()
            return None
        if key == "\x15":
            self._kill(0, self._cursor)
            self._cursor = 0
            self._render()
            return None
        if key == "\x17":
            start = self._cursor
            while start and self._characters[start - 1].isspace():
                start -= 1
            while start and not self._characters[start - 1].isspace():
                start -= 1
            self._kill(start, self._cursor)
            self._cursor = start
            self._render()
            return None
        if key == "\x19":
            self._insert(self._kill_buffer)
            return None
        if key == "\x14":
            self._transpose_characters()
            return None
        if key == "\x0c":
            self._renderer.clear_screen()
            return None
        if key in {"META-b", "META-LEFT"}:
            self._cursor = self._word_start(self._cursor)
            self._render()
            return None
        if key in {"META-f", "META-RIGHT"}:
            self._cursor = self._word_end(self._cursor)
            self._render()
            return None
        if key in {"META-d", "META-DELETE"}:
            if key == "META-d":
                end = self._word_end(self._cursor)
                self._kill(self._cursor, end)
            else:
                start = self._word_start(self._cursor)
                self._kill(start, self._cursor)
                self._cursor = start
            self._render()
            return None
        if key in {"META-c", "META-l", "META-u"}:
            self._change_word_case(key)
            return None
        if isinstance(key, str) and (key.isprintable() or key == "\t"):
            self._insert(key, render=not self._is_pasting)
        return None

    def _insert(self, value, *, render=True):
        self._characters[self._cursor : self._cursor] = value
        self._cursor += len(value)
        if render:
            self._render()

    def _delete_before_cursor(self):
        if not self._cursor:
            return
        self._cursor -= 1
        del self._characters[self._cursor]
        self._render()

    def _delete_at_cursor(self):
        if self._cursor == len(self._characters):
            return
        del self._characters[self._cursor]
        self._render()

    def _kill(self, start, end):
        killed = "".join(self._characters[start:end])
        if killed:
            self._kill_buffer = killed
        del self._characters[start:end]

    def _word_start(self, position):
        while position and not _is_word_character(
            self._characters[position - 1]
        ):
            position -= 1
        while position and _is_word_character(self._characters[position - 1]):
            position -= 1
        return position

    def _word_end(self, position):
        length = len(self._characters)
        while position < length and not _is_word_character(
            self._characters[position]
        ):
            position += 1
        while position < length and _is_word_character(
            self._characters[position]
        ):
            position += 1
        return position

    def _transpose_characters(self):
        length = len(self._characters)
        if length < 2 or not self._cursor:
            return
        right = self._cursor if self._cursor < length else self._cursor - 1
        left = right - 1
        self._characters[left], self._characters[right] = (
            self._characters[right],
            self._characters[left],
        )
        self._cursor = min(length, right + 1)
        self._render()

    def _change_word_case(self, key):
        start = self._cursor
        length = len(self._characters)
        while start < length and not _is_word_character(
            self._characters[start]
        ):
            start += 1
        end = start
        while end < length and _is_word_character(self._characters[end]):
            end += 1
        word = "".join(self._characters[start:end])
        if key == "META-c":
            replacement = word.capitalize()
        elif key == "META-l":
            replacement = word.lower()
        else:
            replacement = word.upper()
        self._characters[start:end] = replacement
        self._cursor = end
        self._render()

    def _move_history(self, direction):
        history = history_values()
        next_index = self._history_index + direction
        if next_index < 0 or next_index > len(history):
            return
        if self._history_index == len(history):
            self._draft = "".join(self._characters)
        self._history_index = next_index
        value = (
            self._draft if next_index == len(history) else history[next_index]
        )
        self._characters = list(value)
        self._cursor = len(self._characters)
        self._render()

    def _reverse_search(self):
        if self._reverse_search_query is None:
            draft = "".join(self._characters)
            self._draft = draft
            self._reverse_search_query = draft
            self._reverse_search_index = len(history_values())
            if not self._show_reverse_search_match(
                self._reverse_search_index
            ):
                self._show_reverse_search_query()
            return
        # Exhausting older matches leaves the oldest match selected. Losing
        # it in favor of the bare query makes another Ctrl-R destructive.
        self._show_reverse_search_match(self._reverse_search_index)

    def _show_reverse_search_match(self, start):
        history = history_values()
        query = self._reverse_search_query
        assert query is not None
        for index in range(min(start, len(history)) - 1, -1, -1):
            if query in history[index]:
                self._reverse_search_index = index
                self._history_index = index
                self._characters = list(history[index])
                self._cursor = len(self._characters)
                self._reverse_search_has_match = True
                self._render()
                return True

        return False

    def _show_reverse_search_query(self):
        query = self._reverse_search_query
        assert query is not None
        self._reverse_search_has_match = False
        self._characters = list(query)
        self._cursor = len(self._characters)
        self._render()

    def _submit(self):
        value = "".join(self._characters)
        self._cursor = len(self._characters)
        self._render()
        self._renderer.submit(defer=self._defer_submission)
        self._editing_finished = True
        return value

    def _cancel(self):
        self._renderer.cancel()
        self._editing_finished = True

    def _render(self):
        text = "".join(self._characters)
        query = self._reverse_search_query
        if query is not None:
            result = _REVERSE_SEARCH_NO_MATCH
            if self._reverse_search_has_match:
                result = (
                    f"{_REVERSE_SEARCH_MATCH_START}{text}"
                    f"{_REVERSE_SEARCH_MATCH_END}"
                )
            text = f"{_REVERSE_SEARCH_PREFIX}{query}: {result}"
            cursor = len(_REVERSE_SEARCH_PREFIX) + len(query)
            self._renderer.render(text, cursor)
            return
        self._renderer.render(text, self._cursor)


def _read_escape_sequence(descriptor):
    sequence = b""
    while True:
        readable, _, _ = select.select([descriptor], [], [], 0.03)
        if not readable:
            return sequence
        character = os.read(descriptor, 1)
        sequence += character
        if character.isalpha() or character in {b"~", b"\r", b"\n"}:
            return sequence


def _decode_character(descriptor, first_byte):
    first = first_byte[0]
    if first < 0x80:
        return first_byte.decode()
    if 0xC2 <= first < 0xE0:
        remaining = 1
    elif 0xE0 <= first < 0xF0:
        remaining = 2
    elif 0xF0 <= first <= 0xF4:
        remaining = 3
    else:
        return "\ufffd"
    value = first_byte + os.read(descriptor, remaining)
    return value.decode("utf-8", errors="replace")


def _decode_extended_key(sequence):
    if len(sequence) == 1 and sequence != b"[":
        character = sequence.decode("latin-1")
        if character in {"\x08", "\x7f"}:
            return "META-DELETE"
        return f"META-{character}"
    modified_arrow = {b"[1;3D": "META-LEFT", b"[1;3C": "META-RIGHT"}.get(
        sequence
    )
    if modified_arrow is not None:
        return modified_arrow
    modified_key = _decode_modify_other_keys(sequence)
    if modified_key is not None:
        return modified_key
    return _decode_csi_u_key(sequence)


def _decode_modify_other_keys(sequence):
    if not sequence.startswith(b"[27;") or not sequence.endswith(b"~"):
        return None
    fields = sequence[1:-1].split(b";")
    try:
        modifiers = int(fields[1]) - 1
        codepoint = int(fields[2])
    except IndexError, ValueError:
        return None
    return _decode_modified_codepoint(codepoint, modifiers)


def _decode_csi_u_key(sequence):
    if not sequence.startswith(b"[") or not sequence.endswith(b"u"):
        return ESCAPE_KEY
    fields = sequence[1:-1].split(b";")
    try:
        codepoint = int(fields[0].split(b":", maxsplit=1)[0])
        modifiers = int(fields[1].split(b":", maxsplit=1)[0]) - 1
    except IndexError, ValueError:
        return ESCAPE_KEY
    if codepoint == 13 and modifiers & 1:
        return "SHIFT_RETURN"
    return _decode_modified_codepoint(codepoint, modifiers)


def _decode_modified_codepoint(codepoint, modifiers):
    if modifiers & 4 and 64 <= codepoint <= 127:
        return chr(codepoint & 0x1F)
    try:
        character = chr(codepoint)
    except ValueError:
        return ESCAPE_KEY
    if modifiers & 2:
        if character in {"\x08", "\x7f"}:
            return "META-DELETE"
        return f"META-{character}"
    return character


def _is_word_character(character):
    return character.isalnum() or character == "_"


def _screen_position(text, columns, prompt_columns):
    row = 0
    column = prompt_columns
    for character in _ANSI_ESCAPE.sub("", text):
        if character == "\n":
            row += 1
            column = 0
            continue
        width = _character_width(character)
        if column + width > columns:
            row += 1
            column = 0
        column += width
    return row, column


def _visual_lines(text, columns):
    lines = [""]
    column = 0
    index = 0
    while index < len(text):
        escape_match = _ANSI_ESCAPE.match(text, index)
        if escape_match is not None:
            lines[-1] += escape_match.group()
            index = escape_match.end()
            continue
        character = text[index]
        index += 1
        if character == "\n":
            lines.append("")
            column = 0
            continue
        width = _character_width(character)
        if column + width > columns:
            lines.append("")
            column = 0
        lines[-1] += character
        column += width
    return lines


def _character_width(character):
    if unicodedata.combining(character):
        return 0
    if unicodedata.east_asian_width(character) in {"F", "W"}:
        return 2
    return 1
