import curses
import logging
import os
import queue
import re
import shutil
import signal
import sys
import termios
import threading
import time
import tty
from contextlib import contextmanager
from pathlib import Path

from clive.completion import CompletionMenu
from clive.constants import ACTIVITY_GUTTER_COLUMNS
from clive.constants import ACTIVITY_IDLE_MARKER
from clive.constants import ACTIVITY_WAITING_MARKER
from clive.constants import ACTIVITY_WORKING_FRAMES
from clive.constants import BACKSPACE
from clive.constants import BRACKETED_PASTE_END
from clive.constants import BRACKETED_PASTE_START
from clive.constants import CTRL_C
from clive.constants import CTRL_D
from clive.constants import CTRL_R
from clive.constants import CTRL_V
from clive.constants import CTRL_Z
from clive.constants import CYAN
from clive.constants import DELETE_BACKWARD
from clive.constants import EOF_KEY
from clive.constants import ESCAPE_KEY
from clive.constants import EVENT_LOOP_CPU_STALL_SECONDS
from clive.constants import EVENT_LOOP_WALL_STALL_SECONDS
from clive.constants import MAX_TERMINAL_OUTPUT_BATCH_CHARS
from clive.constants import NORMAL_CURSOR_KEY_MODE
from clive.constants import REDRAW_TERMINAL
from clive.constants import SECONDARY_STYLE
from clive.constants import SYNCHRONIZED_OUTPUT_END
from clive.constants import SYNCHRONIZED_OUTPUT_START
from clive.constants import USER_STYLE
from clive.terminal.output import processed_terminal_newlines
from clive.terminal.output import write_descriptor_bytes
from clive.terminal.paste import CapturedPaste
from clive.terminal.paste import inline_paste_text
from clive.terminal.paste import InputWakeup
from clive.terminal.paste import PasteReader
from clive.terminal.width import character_width
from clive.worker_thread import shutdown_step
from clive.worker_thread import WorkerThread

log = logging.getLogger(__name__)

_ANSI_ESCAPE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
)
_REVERSE_SEARCH_PREFIX = "(reverse-search) "
_REVERSE_SEARCH_NO_MATCH = "[no match]"
_REVERSE_SEARCH_MATCH_START = f"\x1b[{CYAN}m"
_REVERSE_SEARCH_MATCH_END = "\x1b[39m"


class InputStopped(Exception):
    pass


@contextmanager
def raw_terminal_input(before_restore=None):
    terminal_input = RawTerminalInput(sys.stdin.fileno())
    with terminal_input:
        try:
            yield terminal_input
        finally:
            if before_restore is not None:
                before_restore()


class RawTerminalInput:
    """Own the terminal settings needed to leave and re-enter raw mode."""

    def __init__(self, descriptor):
        self._descriptor = descriptor
        self._previous_settings = None
        self._paste_reader = None

    def paste_reader(
        self, config, *, input_poll_seconds, escape_sequence_seconds
    ):
        if self._paste_reader is None:
            self._paste_reader = PasteReader(
                self._descriptor,
                config,
                input_poll_seconds=input_poll_seconds,
                escape_sequence_seconds=escape_sequence_seconds,
            )
        return self._paste_reader

    def __enter__(self):
        self._previous_settings = termios.tcgetattr(self._descriptor)
        tty.setraw(self._descriptor)
        return self

    def __exit__(self, _error_type, _error, _traceback):
        previous_settings = self._previous_settings
        assert previous_settings is not None
        with shutdown_step("restore terminal settings"):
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


class TerminalSubmission:
    __slots__ = ("_text",)

    def __init__(self, text):
        self._text = text

    @property
    def text(self):
        return self._text


class TerminalRenderer(WorkerThread):
    supports_replace_output = True

    def __init__(
        self,
        stream=None,
        waiting=None,
        journal_replay=None,
        *,
        terminal_screen,
        shutdown,
        operation_timeout_seconds,
    ):
        super().__init__(
            "terminal-renderer",
            shutdown,
            shutdown_timeout_seconds=operation_timeout_seconds,
        )
        self._stream = sys.stdout if stream is None else stream
        self._terminal_screen = terminal_screen
        self._waiting = waiting
        self._journal_replay = journal_replay
        self._descriptor = self._stream.fileno()
        self._commands = queue.Queue()
        self._command_lock = threading.Lock()
        self._active_command = None
        self._pending_command = None
        self._has_released = False
        self._is_closing = False
        self._operation_timeout_seconds = operation_timeout_seconds

    def start(self):
        with self._command_lock:
            self._start_for_command()

    def write(self, text):
        if not isinstance(text, str):
            message = "TerminalRenderer.write() requires str"
            raise TypeError(message)
        self._send(self._write_output, text)
        return len(text)

    def write_command_output(self, data):
        if not isinstance(data, bytes):
            message = "TerminalRenderer.write_command_output() requires bytes"
            raise TypeError(message)
        self._send(self._display_command_output, data, wait=True)
        return len(data)

    def replace_output(self, previous, current):
        self._send(self._replace_output, previous, current, wait=True)

    def fileno(self):
        return self._descriptor

    def isatty(self):
        return True

    def flush(self):
        self._send(self._flush, wait=True)

    def _flush(self):
        pass

    def close(self):
        super().close()
        if self.is_alive():
            return
        self.raise_if_failed()
        log.debug("terminal renderer closed")

    def finish(self):
        with self._command_lock:
            if not self._is_closing:
                self._is_closing = True
                if self._has_started() and not self._has_released:
                    self._commands.put((None, (), None))

    def released(self):
        with self._command_lock:
            self._has_released = True
            for command in (self._active_command, self._pending_command):
                if command is not None and command[-1] is not None:
                    command[-1].set()
            self._release_waiters()

    def start_editing(self, prompt):
        self._send(self._start_editing, prompt, wait=True)

    def render(self, text, cursor, suggestions=()):
        self._send(self._render_snapshot, text, cursor, tuple(suggestions))

    def _render_snapshot(self, text, cursor, suggestions):
        self._snapshot = (text, cursor)
        self._suggestions = suggestions
        self._draw_snapshot()

    def submit(self, submission):
        self._send(self._submit, submission, wait=True)

    def commit_submission(self, submission):
        self._send(self._commit_submission, submission, wait=True)

    def begin_waiting(self, speed):
        """Show the waiting strip until something is displayed."""
        if self._waiting is not None:
            self._send(self._begin_waiting, speed)

    @property
    def supports_waiting(self):
        return self._waiting is not None

    def end_waiting(self):
        if self._waiting is not None:
            self._send(self._end_waiting)

    def configure_activity(self, status_callback, frame_seconds):
        """Read session activity on the renderer thread without owning it."""
        self._send(self._configure_activity, status_callback, frame_seconds)

    def _configure_activity(self, status_callback, frame_seconds):
        self._activity_status = status_callback
        self._activity_frame_seconds = frame_seconds
        self._draw_snapshot()

    def discard_submission(self, submission):
        self._send(self._discard_submission, submission, wait=True)

    def cancel(self):
        self._send(self._cancel, wait=True)

    def _cancel(self):
        self._erase_editor()
        self._stop_editing()

    def clear_screen(self):
        self._send(self._clear_screen, wait=True)

    def _clear_screen(self):
        self._erase_editor()
        self._write("\x1b[2J\x1b[H")
        self._realized_wrap = False
        self._draw_snapshot()

    def suspend(self):
        self._send(self._suspend_editing, wait=True)

    def resume(self):
        self._send(self._resume_editing, wait=True, replay=True)

    def redraw_journal(self):
        self._send(self._repaint, wait=True, replay=True)

    def _repaint(self):
        self._redraw_journal()
        self._draw_snapshot()

    def _send(self, action, *arguments, wait=False, replay=False):
        completed = threading.Event() if wait else None
        with self._command_lock:
            self._start_for_command()
            self.raise_if_failed()
            self._commands.put((action, arguments, completed))
        if completed is not None:
            if replay:
                completed.wait()
            elif not completed.wait(timeout=self._operation_timeout_seconds):
                message = "terminal renderer command timed out"
                raise TimeoutError(message)
            self.raise_if_failed()

    def _start_for_command(self):
        if self._is_closing or self._has_released:
            message = "renderer is closed"
            raise ValueError(message)
        if not self._has_started():
            super().start()

    def work(self):
        curses.setupterm(fd=self._descriptor)
        self._prompt = ""
        self._snapshot = ("", 0)
        self._suggestions = ()
        self._pending_submissions = {}
        self._is_editing = False
        self._activity_status = None
        self._activity_frame_seconds = 0.0
        self._activity_marker = ""
        self._overlay_column = None
        self._overlay_cursor_rows = 0
        self._realized_wrap = False
        while True:
            self._active_command = self._pending_command
            self._pending_command = None
            if self._active_command is None:
                try:
                    self._active_command = self._commands.get(
                        timeout=self._wait_timeout()
                    )
                except queue.Empty:
                    with _stall_report("indicator_timer"):
                        self._advance_indicators()
                    continue
            if self._dispatch(self._active_command):
                return

    def _dispatch(self, command):
        action = command[0]
        event = "close" if action is None else action.__name__.removeprefix("_")
        with _stall_report(event):
            # Release must be able to reach lookahead if execution fails.
            command, self._pending_command = self._coalesce(command)
            self._execute(command)
        return action is None

    def _begin_waiting(self, speed):
        waiting = self._waiting
        assert waiting is not None
        waiting.begin(speed)
        self._draw_snapshot()

    def _end_waiting(self):
        waiting = self._waiting
        assert waiting is not None
        waiting.end()
        self._draw_snapshot()

    def _wait_timeout(self):
        intervals = []
        if self._waiting is not None and self._waiting.is_armed:
            intervals.append(self._waiting.frame_seconds)
        if self._activity_status is not None and self._is_editing:
            intervals.append(self._activity_frame_seconds)
        return min(intervals) if intervals else None

    def _advance_indicators(self):
        waiting = self._waiting is not None and self._waiting.is_armed
        if not waiting and self._current_activity_marker() == (
            self._activity_marker
        ):
            return
        self._write(SYNCHRONIZED_OUTPUT_START)
        try:
            self._draw_snapshot()
        finally:
            self._write(SYNCHRONIZED_OUTPUT_END)

    def _coalesce(self, command):
        action, arguments, _ = command
        if action not in (self._render_snapshot, self._write_output):
            return command, None
        while True:
            if (
                action == self._write_output
                and len(arguments[0]) >= MAX_TERMINAL_OUTPUT_BATCH_CHARS
            ):
                return (action, arguments, None), None
            try:
                following = self._commands.get_nowait()
            except queue.Empty:
                return (action, arguments, None), None
            if following[0] != action:
                return (action, arguments, None), following
            if action == self._render_snapshot:
                arguments = following[1]
            else:
                arguments = (arguments[0] + following[1][0],)

    def _execute(self, command):
        action, arguments, completed = command
        if action == self._write_output:
            log.debug(
                "terminal renderer command=write characters=%d",
                len(arguments[0]),
            )
        elif action == self._render_snapshot:
            log.debug(
                "terminal renderer command=render characters=%d cursor=%d",
                len(arguments[0]),
                arguments[1],
            )
        else:
            log.debug(
                "terminal renderer command=%s",
                "close" if action is None else action.__name__,
            )
        self._write(SYNCHRONIZED_OUTPUT_START)
        try:
            if action is None:
                self._suspend_editing()
            else:
                action(*arguments)
        finally:
            self._write(SYNCHRONIZED_OUTPUT_END)
        if completed is not None:
            completed.set()

    def _start_editing(self, prompt):
        self._prompt = prompt
        self._snapshot = ("", 0)
        self._suggestions = ()
        if self._is_editing:
            return
        self._enable_editing()

    def _stop_editing(self):
        self._write(f"\x1b[?2004l\x1b[<u{NORMAL_CURSOR_KEY_MODE}")
        self._is_editing = False
        self._overlay_column = None

    def _suspend_editing(self):
        if not self._is_editing:
            return
        self._erase_editor()
        self._stop_editing()

    def _resume_editing(self):
        if self._is_editing:
            return
        self._redraw_journal()
        self._enable_editing()
        self._draw_snapshot()

    def _enable_editing(self):
        self._is_editing = True
        self._write(f"{NORMAL_CURSOR_KEY_MODE}\x1b[>1u\x1b[?2004h")

    def _redraw_journal(self):
        if self._journal_replay is None:
            return
        self._overlay_column = None
        self._realized_wrap = False
        self._write(REDRAW_TERMINAL)
        self._journal_replay(RendererOutput(self))

    def _submit(self, submission):
        self._pending_submissions[submission] = None
        self._snapshot = ("", 0)
        self._draw_snapshot()

    def _commit_submission(self, submission):
        self._remove_submission(submission)
        # Pending rows can sit below a waiting strip. Materialize the input
        # at the output cursor rather than treating overlay rows as output.
        if self._is_editing:
            self._erase_editor()
        value = submission.text
        column, wrap_pending = self._terminal_screen.output_cursor()
        if column or wrap_pending:
            self._write("\r\n")
        if value:
            self._write_submission(value)
        else:
            self._write("\x1b[0m")
        self._write("\r\n")
        self._realized_wrap = False
        self._draw_snapshot()

    def _discard_submission(self, submission):
        self._remove_submission(submission)
        self._draw_snapshot()

    def _remove_submission(self, submission):
        if submission not in self._pending_submissions:
            message = "submission is not pending on this renderer"
            raise ValueError(message)
        del self._pending_submissions[submission]

    def _write_output(self, text):
        self._begin_output()
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
        if self._realized_wrap:
            # The editor already forced this wrap to protect the last cell.
            # A following newline completes that line, not an extra blank one.
            index = 0
            while match := _ANSI_ESCAPE.match(text, index):
                index = match.end()
            if text.startswith("\r\n", index):
                text = text[:index] + text[index + 2 :]
                self._realized_wrap = False
            elif index < len(text):
                self._realized_wrap = False
        self._write(text)
        self._draw_snapshot()

    def _display_command_output(self, data):
        self._begin_output()
        self._realized_wrap = False
        self._terminal_screen.feed_command_output(data)
        with processed_terminal_newlines(self._stream):
            write_descriptor_bytes(self._descriptor, data)
        self._draw_snapshot()

    def _begin_output(self):
        # Anything displayed counts as the response arriving, so the
        # strip needs no separate signal per token: it hides on the
        # first output and returns when output stops.
        if self._waiting is not None:
            self._waiting.note_activity(time.monotonic())
        if self._is_editing:
            self._erase_editor()

    def _replace_output(self, previous, current):
        if not previous:
            self._write_output(current)
            return
        if self._is_editing:
            self._erase_editor()
        columns = shutil.get_terminal_size().columns
        previous_rows = len(_visual_lines(previous, columns))
        if self._realized_wrap:
            previous_rows += 1
        self._write("\r")
        self._move_up(previous_rows - 1)
        self._put_cap("ed", b"\x1b[J")
        self._realized_wrap = False
        current = current.replace("\r\n", "\n").replace("\n", "\r\n")
        self._write(current)
        self._draw_snapshot()

    def _erase_editor(self):
        self._return_to_output_cursor()
        self._put_cap("ed", b"\x1b[J")
        self._overlay_column = None

    def _draw_snapshot(self):
        if not self._is_editing:
            return
        text, cursor = self._snapshot
        self._put_cap("civis", b"\x1b[?25l")
        try:
            self._return_to_output_cursor()
            column, wrap_pending = self._terminal_screen.output_cursor()
            if wrap_pending:
                self._write("\r\n")
                column = 0
                self._realized_wrap = True
            self._put_cap("ed", b"\x1b[J")
            columns = shutil.get_terminal_size().columns
            rows_from_output = 0
            if column:
                self._write("\r\n")
                rows_from_output = 1
            rows_from_output += self._draw_waiting(columns)
            for submission in self._pending_submissions:
                value = submission.text
                if value:
                    self._write_submission(value, columns)
                else:
                    self._write("\x1b[0m")
                    self._put_cap("el", b"\x1b[K")
                self._write("\r\n")
                rows_from_output += len(_visual_lines(value, columns))
            self._activity_marker = self._current_activity_marker()
            if (
                self._activity_status is not None
                and columns > ACTIVITY_GUTTER_COLUMNS
            ):
                gutter = ACTIVITY_GUTTER_COLUMNS
            else:
                gutter = 0
            input_columns = columns - gutter
            self._write_colored_text(text, input_columns, gutter=gutter)
            end_row, _ = _screen_position(text, input_columns, 0)
            cursor_row, cursor_column = _screen_position(
                text[:cursor], input_columns, 0
            )
            for suggestion in self._suggestions:
                self._write("\r\n")
                self._put_cap("el", b"\x1b[K")
                # A row wider than the terminal would wrap and break the
                # count of rows the cursor has to climb back over.
                self._write(_visual_lines(suggestion, columns)[0])
                self._write("\x1b[0m")
            rows_below_cursor = end_row - cursor_row + len(self._suggestions)
            self._move_up(rows_below_cursor)
            self._write("\r")
            self._move_right(cursor_column + gutter)
            self._overlay_cursor_rows = rows_from_output + cursor_row
            self._overlay_column = column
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

    def _current_activity_marker(self):
        if self._activity_status is None:
            return ""
        status = self._activity_status()
        if status == "working":
            frame = int(time.monotonic() / self._activity_frame_seconds)
            return ACTIVITY_WORKING_FRAMES[frame % len(ACTIVITY_WORKING_FRAMES)]
        if status == "waiting":
            return ACTIVITY_WAITING_MARKER
        return ACTIVITY_IDLE_MARKER

    def _write_colored_text(self, text, columns=None, *, style=None, gutter=0):
        if columns is None:
            columns = shutil.get_terminal_size().columns
        if style is None:
            style = self._prompt
        lines = _visual_lines(text, columns)
        for index, line in enumerate(lines):
            self._write(style)
            self._put_cap("el", b"\x1b[K")
            if gutter:
                if index == 0:
                    if self._prompt:
                        self._write(f"\x1b[{SECONDARY_STYLE}m")
                    self._write(self._activity_marker)
                    self._write("\x1b[39m")
                    self._write(" " * (gutter - 1))
                else:
                    self._write(" " * gutter)
            self._write(style)
            self._write(line)
            self._write("\x1b[0m")
            if index < len(lines) - 1:
                self._write("\r\n")

    def _write_submission(self, text, columns=None):
        style = f"\x1b[{USER_STYLE}m" if self._prompt and text else ""
        self._write_colored_text(text, columns, style=style)

    def _return_to_output_cursor(self):
        if self._overlay_column is None:
            return
        self._move_up(self._overlay_cursor_rows)
        self._write("\r")
        self._move_right(self._overlay_column)

    def _put_cap(self, name, fallback):
        capability = curses.tigetstr(name) or fallback
        self._write(capability)

    def _move_up(self, lines):
        self._move("cuu", "cuu1", b"\x1b[A", lines)

    def _move_right(self, columns):
        self._move("cuf", "cuf1", b"\x1b[C", columns)

    def _move(self, name, single_name, single_fallback, count):
        # A zero count must emit nothing: many terminals treat a
        # parameter of 0 as 1.
        if count <= 0:
            return
        capability = curses.tigetstr(name)
        if capability is not None:
            self._write(curses.tparm(capability, count))
            return
        for _ in range(count):
            self._put_cap(single_name, single_fallback)

    def _write(self, value):
        data = value.encode() if isinstance(value, str) else value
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


class RendererOutput:
    """Let journal rendering write directly from the renderer thread."""

    supports_replace_output = True

    def __init__(self, renderer):
        self._renderer = renderer

    def write(self, text):
        self._renderer._write_output(text)
        return len(text)

    def write_command_output(self, data):
        self._renderer._display_command_output(data)
        return len(data)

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
        stop,
        terminal_input,
        interrupt=None,
        input_history,
        input_poll_seconds,
        escape_sequence_seconds,
        completion_engine,
        paste_command=None,
        paste_config=None,
    ):
        self._prompt = prompt.replace("\x01", "").replace("\x02", "")
        self._renderer = renderer
        self._characters = []
        self._cursor = 0
        self._input_history = input_history
        self._history_index = len(self._input_history)
        self._draft = ""
        self._is_pasting = False
        self._editing_finished = False
        self._stop = stop
        self._terminal_input = terminal_input
        self._interrupt = interrupt
        self._kill_buffer = ""
        self._reverse_search_query = None
        self._reverse_search_index = self._history_index
        self._reverse_search_has_match = False
        self._input_poll_seconds = input_poll_seconds
        self._escape_sequence_seconds = escape_sequence_seconds
        self._paste_command = paste_command
        self._paste_config = paste_config
        self._completion_engine = completion_engine
        self._completion_revision = completion_engine.revision()
        self._menu = CompletionMenu(completion_engine)

    def _abandon_request(self):
        """Spend the keypress on a request in flight, if there is one.

        The editor keeps its draft either way, so abandoning a response
        never costs the user the line they were composing.
        """
        return self._interrupt is not None and self._interrupt()

    def read(self):
        terminal_input = self._terminal_input
        reader = terminal_input.paste_reader(
            self._paste_config if self._paste_command is not None else None,
            input_poll_seconds=self._input_poll_seconds,
            escape_sequence_seconds=self._escape_sequence_seconds,
        )
        try:
            self._renderer.start_editing(self._prompt)
            self._render()
            while True:
                key = self._read_key(reader)
                result = self._handle_key(key, terminal_input)
                if result is not None:
                    return result
        finally:
            if not self._editing_finished:
                self._renderer.cancel()

    def _read_key(self, reader):
        try:
            key = reader.next_input(
                self._stop, wakeup=self._completion_update_pending
            )
        except InterruptedError:
            return "STOP"
        except InputWakeup:
            return "COMPLETION_UPDATE"
        return _decode_escape_key(key) if isinstance(key, bytes) else key

    def _completion_update_pending(self):
        revision = self._completion_engine.revision()
        if revision == self._completion_revision:
            return False
        self._completion_revision = revision
        return True

    def _handle_key(self, key, terminal_input):
        if key == "COMPLETION_UPDATE":
            self._render()
            return None
        if isinstance(key, CapturedPaste):
            self._accept_paste(key)
            return None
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
        if key == CTRL_V and not self._is_pasting:
            self._paste_clipboard()
            return None
        if key == CTRL_R and not self._is_pasting:
            self._reverse_search()
            return None
        if self._handle_search_key(key):
            return None
        if self._menu.is_active and self._handle_menu_key(key):
            return None
        # Pasted printable characters need no shortcut or completion dispatch.
        # Search/menu handling stays above this path; controls stay below it.
        if (
            self._is_pasting
            and isinstance(key, str)
            and len(key) == 1
            and key.isprintable()
        ):
            self._insert(key, render=False)
            return None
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
            self._history_index = len(self._input_history)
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
        if key in {"LEFT", "\x02"}:
            self._move_cursor(max(0, self._cursor - 1))
            return None
        if key in {"RIGHT", "\x06"}:
            self._move_cursor(min(len(self._characters), self._cursor + 1))
            return None
        if key in {"UP", "\x10"}:
            self._move_history(-1)
            return None
        if key in {"DOWN", "\x0e"}:
            self._move_history(1)
            return None
        if key in {"HOME", "\x01"}:
            self._move_cursor(0)
            return None
        if key in {"END", "\x05"}:
            self._move_cursor(len(self._characters))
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
            self._backward_kill_word()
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
            self._move_cursor(self._word_start(self._cursor))
            return None
        if key in {"META-f", "META-RIGHT"}:
            self._move_cursor(self._word_end(self._cursor))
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
        if key == "\t" and not self._is_pasting and self._complete():
            return None
        if not self._is_pasting and self._commit_completion(key):
            return None
        if isinstance(key, str) and (key.isprintable() or key == "\t"):
            self._insert(key, render=not self._is_pasting)
        return None

    def _accept_paste(self, paste):
        try:
            if paste.error is not None:
                raise ValueError(paste.error)
            if not paste.data:
                return
            text = inline_paste_text(paste.data, self._paste_config)
            if text is None:
                assert self._paste_command is not None
                result = self._paste_command.capture(paste.data)
                text = self._paste_output_text(result)
        except Exception as error:
            self._renderer.write(f"paste failed: {error}\n")
            return
        self._insert_paste_text(text)

    def _paste_clipboard(self):
        try:
            if self._paste_command is None:
                message = "clipboard paste is unavailable"
                raise RuntimeError(message)
            result = self._paste_command.read()
            text = self._paste_output_text(result)
        except Exception as error:
            self._renderer.write(f"paste failed: {error}\n")
            return
        self._insert_paste_text(text)

    def _paste_output_text(self, result):
        artifacts = result.get("artifacts", (result,))
        return " ".join(
            f"[pasted {Path(artifact['output_path']).name}]"
            for artifact in artifacts
        )

    def _insert_paste_text(self, text):
        self._reverse_search_query = None
        self._menu.deactivate()
        self._insert(text)

    def _insert(self, value, *, render=True):
        self._characters[self._cursor : self._cursor] = value
        self._cursor += len(value)
        if render:
            self._render()

    def _move_cursor(self, position):
        self._cursor = position
        self._render()

    def _handle_menu_key(self, key):
        """Spend a key on the open menu, when the menu wants it.

        Only a menu the user opened claims these keys, so Up, Down,
        Return and Escape keep their ordinary meanings until then.
        """
        if key in {"UP", "\x10"}:
            self._menu.move(-1)
        elif key in {"DOWN", "\x0e", "\t"}:
            self._menu.move(1)
        elif key == "\r":
            self._accept_completion()
            return True
        elif key == ESCAPE_KEY:
            self._menu.dismiss()
        else:
            return False
        self._render()
        return True

    def _complete(self):
        """Complete the span the cursor sits in, if there is one.

        Tab inside a completable span always means completion, so a span
        that matches nothing leaves the line alone rather than dropping a
        tab into the middle of it.
        """
        proposal = self._menu.proposal
        if proposal is None:
            return False
        token = proposal.token(self._characters)
        entry = proposal.exact(token)
        if entry is None and proposal.total == 1:
            entry = proposal.matches[0]
        if entry is not None:
            self._replace_span(proposal.start, proposal.end, entry.value)
            return True
        if proposal.partial.startswith(token) and proposal.partial != token:
            self._replace_span(proposal.start, proposal.end, proposal.partial)
            return True
        # Nothing left to type that every candidate shares, so the
        # remaining choice is the user's to make.
        self._menu.activate()
        self._render()
        return True

    def _accept_completion(self):
        entry = self._menu.selection()
        proposal = self._menu.proposal
        if entry is None or proposal is None:
            return
        self._menu.deactivate()
        self._replace_span(proposal.start, proposal.end, entry.value)

    def _commit_completion(self, key):
        """Let a source finish a span on the key that closes it."""
        if not isinstance(key, str):
            return False
        replacement = self._menu.commit(self._characters, self._cursor, key)
        if replacement is None:
            return False
        start, end, value = replacement
        self._replace_span(start, end, value)
        return True

    def _replace_span(self, start, end, replacement):
        self._characters[start:end] = replacement
        self._cursor = start + len(replacement)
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

    def _backward_kill_word(self):
        start = self._cursor
        while start and self._characters[start - 1].isspace():
            start -= 1
        while start and not self._characters[start - 1].isspace():
            start -= 1
        self._kill(start, self._cursor)
        self._cursor = start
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
        end = self._word_end(start)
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
        history = self._input_history.values()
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

    def _handle_search_key(self, key):
        if self._reverse_search_query is None:
            return False
        if key in {BACKSPACE, DELETE_BACKWARD}:
            self._reverse_search_query = self._reverse_search_query[:-1]
            end = len(self._input_history)
        elif (
            isinstance(key, str)
            and len(key) == 1
            and (key.isprintable() or key == "\t")
        ):
            self._reverse_search_query += key
            end = self._reverse_search_index + 1
        else:
            self._reverse_search_query = None
            return False
        if not self._show_reverse_search_match(end):
            self._show_reverse_search_query()
        return True

    def _reverse_search(self):
        if self._reverse_search_query is None:
            draft = "".join(self._characters)
            self._draft = draft
            self._reverse_search_query = draft
            self._reverse_search_index = len(self._input_history)
            if not self._show_reverse_search_match(self._reverse_search_index):
                self._show_reverse_search_query()
            return
        # Exhausting older matches leaves the oldest match selected. Losing
        # it in favor of the bare query makes another Ctrl-R destructive.
        self._show_reverse_search_match(self._reverse_search_index)

    def _show_reverse_search_match(self, start):
        query = self._reverse_search_query
        assert query is not None
        match = self._input_history.find_before(query, start)
        if match is None:
            return False

        index, value = match
        self._reverse_search_index = index
        self._history_index = index
        self._characters = list(value)
        self._cursor = len(self._characters)
        self._reverse_search_has_match = True
        self._render()
        return True

    def _show_reverse_search_query(self):
        query = self._reverse_search_query
        assert query is not None
        self._reverse_search_has_match = False
        self._characters = list(query)
        self._cursor = len(self._characters)
        self._render()

    def _submit(self):
        value = "".join(self._characters)
        if value.strip() == "/paste" and self._paste_command is not None:
            self._characters.clear()
            self._cursor = 0
            self._paste_clipboard()
            self._render()
            return None
        self._cursor = len(self._characters)
        self._render()
        submission = TerminalSubmission(value)
        self._renderer.submit(submission)
        self._editing_finished = True
        return submission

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
        self._menu.refresh(self._characters, self._cursor)
        self._renderer.render(text, self._cursor, self._menu.rows())


def _decode_escape_key(sequence):
    return {
        BRACKETED_PASTE_START[1:]: "PASTE_START",
        BRACKETED_PASTE_END[1:]: "PASTE_END",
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
        b"OA": "UP",
        b"OB": "DOWN",
        b"OC": "RIGHT",
        b"OD": "LEFT",
        b"OH": "HOME",
        b"OF": "END",
    }.get(sequence, _decode_extended_key(sequence))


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


@contextmanager
def _stall_report(event):
    wall_started = time.perf_counter()
    cpu_started = time.thread_time()
    try:
        yield
    finally:
        wall_seconds = time.perf_counter() - wall_started
        cpu_seconds = time.thread_time() - cpu_started
        if (
            cpu_seconds > EVENT_LOOP_CPU_STALL_SECONDS
            or wall_seconds > EVENT_LOOP_WALL_STALL_SECONDS
        ):
            log.critical(
                "terminal event loop stalled event=%s cpu_ms=%.3f wall_ms=%.3f",
                event,
                cpu_seconds * 1000,
                wall_seconds * 1000,
            )


def _screen_position(text, columns, prompt_columns):
    row_count = 0
    column = prompt_columns
    for _, width in _wrapped_rows(text, columns, prompt_columns):
        row_count += 1
        column = width
    return row_count - 1, column


def _visual_lines(text, columns):
    return [line for line, _ in _wrapped_rows(text, columns, 0)]


def _wrapped_rows(text, columns, column):
    start = index = 0
    while index < len(text):
        if match := _ANSI_ESCAPE.match(text, index):
            index = match.end()
            continue
        character = text[index]
        if character == "\n":
            yield text[start:index], column
            index += 1
            start = index
            column = 0
            continue
        width = character_width(character)
        if column + width > columns:
            yield text[start:index], column
            start = index
            column = 0
        column += width
        index += 1
    yield text[start:], column
