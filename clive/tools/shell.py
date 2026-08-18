import codecs
import errno
import fcntl
import logging
import os
import pty
import secrets
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
from contextlib import suppress
from pathlib import Path

from clive.constants import COMMAND_OUTPUT_DIRECTORY
from clive.constants import ID_ALPHABET
from clive.constants import ID_LENGTH
from clive.constants import NONINTERACTIVE_PAGER
from clive.constants import SHELL_CLEANUP_GRACE_SECONDS
from clive.constants import SHELL_POLL_SECONDS

log = logging.getLogger(__name__)

DEFAULT_SHELL_TIMEOUT_SECONDS = 120
DEFAULT_MAX_SHELL_OUTPUT_BYTES = 200_000

_TERMINAL_QUERIES = (b"\x1b]10;?\x07", b"\x1b]11;?\x07", b"\x1b[c")


class _TerminalQueryFilter:
    """Consume terminal queries that the isolated PTY cannot answer."""

    def __init__(self):
        self._pending = b""

    def feed(self, chunk):
        data = self._pending + chunk
        self._pending = b""
        for query in _TERMINAL_QUERIES:
            data = data.replace(query, b"")
        pending_size = 0
        for query in _TERMINAL_QUERIES:
            for size in range(1, min(len(data), len(query) - 1) + 1):
                if data.endswith(query[:size]):
                    pending_size = max(pending_size, size)
        if pending_size:
            self._pending = data[-pending_size:]
            data = data[:-pending_size]
        return data

    def flush(self):
        pending = self._pending
        self._pending = b""
        return pending


class ShellCancellation:
    """Lets the input thread interrupt the active local command."""

    def __init__(self):
        self._lock = threading.Lock()
        self._process = None
        self._cancelled = False

    @property
    def is_cancelled(self):
        with self._lock:
            return self._cancelled

    def cancel(self):
        log.info("shell cancellation requested")
        with self._lock:
            self._cancelled = True
            process = self._process
        if process is not None:
            self._interrupt(process)

    def attach(self, process):
        with self._lock:
            self._process = process
            cancelled = self._cancelled
        if cancelled:
            self._interrupt(process)

    def detach(self, process):
        with self._lock:
            if self._process is process:
                self._process = None

    def reset(self):
        with self._lock:
            self._process = None
            self._cancelled = False

    @staticmethod
    def _interrupt(process):
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGINT)


def new_output_path(directory):
    """Claim an unused output log in the session's artifact directory."""
    output_directory = Path(directory) / COMMAND_OUTPUT_DIRECTORY
    output_directory.mkdir(parents=True, exist_ok=True)
    while True:
        output_id = "".join(
            secrets.choice(ID_ALPHABET) for _ in range(ID_LENGTH)
        )
        output_path = output_directory / f"{output_id}_output.log"
        try:
            output_path.open("x", encoding="utf-8").close()
        except FileExistsError:
            continue
        return output_path


def bounded_output(output, max_output_bytes):
    """Clip output to a byte budget, reporting whether it was clipped.

    Every command tees its whole output to a file, so clipping bounds
    what reaches the terminal and the model without losing anything.
    """
    encoded = output.encode("utf-8")
    if len(encoded) <= max_output_bytes:
        return output, False
    # A UTF-8 prefix is valid except for a character cut at the end.
    clipped = encoded[:max_output_bytes].decode("utf-8", errors="ignore")
    return f"{clipped}{truncation_marker(max_output_bytes)}", True


def truncation_marker(max_output_bytes):
    return f"\n[output truncated at {max_output_bytes} bytes]"


class ShellExecutor:
    def __init__(
        self,
        root,
        output_directory,
        *,
        timeout_seconds,
        max_output_bytes=DEFAULT_MAX_SHELL_OUTPUT_BYTES,
    ):
        self._root = root
        self._output_directory = output_directory
        self._timeout_seconds = timeout_seconds
        self._max_output_bytes = max_output_bytes

    def execute(self, key, command, cancel=None):
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(argument, str) for argument in command)
        ):
            return {
                "key": key,
                "status": "error",
                "reason": "shell needs a non-empty string argument list",
            }
        output, process, timed_out = _run_pty_command(
            command,
            self._root,
            timeout_seconds=self._timeout_seconds,
            cancel=cancel,
            emit=None,
        )
        if timed_out:
            log.warning(
                "tool shell timed out key=%s pid=%d timeout=%s",
                key,
                process.pid,
                self._timeout_seconds,
            )
            return {
                "key": key,
                "status": "timeout",
                "reason": f"command exceeded {self._timeout_seconds} seconds",
                **self._recorded(output),
            }
        if cancel is not None and cancel.is_cancelled:
            log.info("tool shell interrupted key=%s pid=%d", key, process.pid)
            return {
                "key": key,
                "status": "interrupted",
                **self._recorded(output),
            }
        status = "ok" if process.returncode == 0 else "failed"
        log.info(
            "tool shell completed key=%s pid=%d status=%s exit_code=%d "
            "output_bytes=%d",
            key,
            process.pid,
            status,
            process.returncode,
            len(output),
        )
        return {
            "key": key,
            "status": status,
            "exit_code": process.returncode,
            **self._recorded(output),
        }

    def _recorded(self, output):
        """Tee the whole output, then report the part that is passed on."""
        output_path = new_output_path(self._output_directory)
        output_path.write_bytes(output)
        clipped_bytes = output[: self._max_output_bytes]
        clipped = clipped_bytes.decode("utf-8", errors="replace")
        truncated = len(output) > self._max_output_bytes
        if truncated:
            clipped += truncation_marker(self._max_output_bytes)
        displayed_bytes = min(len(output), self._max_output_bytes)
        return {
            "output": clipped,
            "truncated": truncated,
            "output_path": str(output_path),
            "displayed_bytes": displayed_bytes,
            "max_output_bytes": self._max_output_bytes,
        }


def run_shell_command(
    command,
    shell_log,
    session_directory,
    *,
    max_output_bytes=DEFAULT_MAX_SHELL_OUTPUT_BYTES,
    emit,
    cancel=None,
):
    """Run a command the user typed, displaying output as it arrives.

    The command is not bounded in time: the user is present, watching it,
    and owns the interrupt. Its output is bounded the same way a model's
    is, and the whole output reaches the file either way. The count of
    bytes actually shown is returned so a replay can show the same ones.
    """
    output_path = new_output_path(session_directory)
    written = 0
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    with output_path.open("ab") as output_log:

        def consume(chunk):
            nonlocal written
            output_log.write(chunk)
            output_log.flush()
            text = decoder.decode(chunk)
            shell_log.write(text)
            shell_log.flush()
            written = _display_bytes_within_budget(
                emit, chunk, written, max_output_bytes
            )

        output, process, _ = _run_pty_command(
            ["zsh", "-c", command],
            None,
            timeout_seconds=None,
            cancel=cancel,
            emit=consume,
        )
        tail = decoder.decode(b"", final=True)
        if tail:
            shell_log.write(tail)
            shell_log.flush()
    truncated = written > max_output_bytes
    displayed = max_output_bytes if truncated else written
    log.info(
        "user shell completed pid=%d exit_code=%d output_bytes=%d "
        "displayed_bytes=%d truncated=%s",
        process.pid,
        process.returncode,
        len(output),
        displayed,
        truncated,
    )
    return process.returncode, output_path, displayed, truncated


def _run_pty_command(
    command, cwd, *, timeout_seconds, cancel, emit
):
    """Run one command with terminal output and clean up its process group."""
    master, slave = pty.openpty()
    _disable_output_newline_translation(slave)
    size = _resize_pty(master, None)
    process = None
    output = bytearray()
    timed_out = False
    deadline = (
        None if timeout_seconds is None else time.monotonic() + timeout_seconds
    )
    cancellation_deadline = None
    cleanup_deadline = None
    query_filter = _TerminalQueryFilter()
    try:
        environment = dict(os.environ)
        environment["PAGER"] = NONINTERACTIVE_PAGER
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        )
        log.info("pty shell started pid=%d", process.pid)
        os.close(slave)
        slave = -1
        if cancel is not None:
            cancel.attach(process)
        while True:
            now = time.monotonic()
            new_size = _resize_pty(master, size)
            if new_size != size:
                size = new_size
                _signal_process_group(process, signal.SIGWINCH)
            if deadline is not None and now >= deadline and not timed_out:
                timed_out = True
                _signal_process_group(process, signal.SIGKILL)
            if cancel is not None and cancel.is_cancelled:
                if cancellation_deadline is None:
                    cancellation_deadline = now + SHELL_CLEANUP_GRACE_SECONDS
                elif now >= cancellation_deadline:
                    _signal_process_group(process, signal.SIGKILL)
            if process.poll() is not None and cleanup_deadline is None:
                _signal_process_group(process, signal.SIGTERM)
                cleanup_deadline = now + SHELL_CLEANUP_GRACE_SECONDS
            if cleanup_deadline is not None and now >= cleanup_deadline:
                _signal_process_group(process, signal.SIGKILL)
                break
            wait = SHELL_POLL_SECONDS
            candidates = (deadline, cancellation_deadline, cleanup_deadline)
            for candidate in candidates:
                if candidate is not None:
                    wait = min(wait, max(0, candidate - now))
            readable, _, _ = select.select([master], [], [], wait)
            if not readable:
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                chunk = b""
            if not chunk:
                if process.poll() is not None:
                    _signal_process_group(process, signal.SIGTERM)
                    _signal_process_group(process, signal.SIGKILL)
                    break
                continue
            chunk = query_filter.feed(chunk)
            if not chunk:
                continue
            output.extend(chunk)
            if emit is not None:
                emit(chunk)
    finally:
        if process is not None:
            if process.poll() is None:
                _signal_process_group(process, signal.SIGKILL)
            process.wait(timeout=SHELL_CLEANUP_GRACE_SECONDS)
            if cancel is not None:
                cancel.detach(process)
        if slave >= 0:
            os.close(slave)
        os.close(master)
    pending = query_filter.flush()
    output.extend(pending)
    if pending and emit is not None:
        emit(pending)
    return bytes(output), process, timed_out


def _disable_output_newline_translation(slave):
    attributes = termios.tcgetattr(slave)
    attributes[1] &= ~termios.ONLCR
    termios.tcsetattr(slave, termios.TCSANOW, attributes)


def _resize_pty(master, previous):
    try:
        size = os.get_terminal_size(sys.stdout.fileno())
    except OSError, ValueError:
        size = os.terminal_size((80, 24))
    current = (size.columns, size.lines)
    if current != previous:
        dimensions = struct.pack("HHHH", size.lines, size.columns, 0, 0)
        fcntl.ioctl(master, termios.TIOCSWINSZ, dimensions)
    return current


def _signal_process_group(process, requested_signal):
    with suppress(ProcessLookupError):
        os.killpg(process.pid, requested_signal)


def _display_bytes_within_budget(emit, chunk, written, max_output_bytes):
    """Emit command bytes until the budget is spent, then the marker once."""
    if written > max_output_bytes:
        return written
    remaining = max_output_bytes - written
    if len(chunk) <= remaining:
        emit(chunk.decode("utf-8", errors="replace"))
        return written + len(chunk)
    clipped = chunk[:remaining].decode("utf-8", errors="ignore")
    emit(f"{clipped}{truncation_marker(max_output_bytes)}\n")
    return max_output_bytes + 1
