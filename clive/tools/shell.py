import codecs
import errno
import fcntl
import logging
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import termios
import time
from contextlib import contextmanager
from contextlib import ExitStack
from contextlib import suppress
from pathlib import Path

from clive.constants import NONINTERACTIVE_PAGER_ENVIRONMENT
from clive.constants import SHELL_CLEANUP_GRACE_SECONDS
from clive.constants import SHELL_POLL_SECONDS
from clive.output_artifacts import claim_output_writes
from clive.output_artifacts import declare_terminal_output
from clive.output_artifacts import new_output_path
from clive.tools.process import ProcessGroup
from clive.tools.tool import resolve_cwd

log = logging.getLogger(__name__)

_TERMINAL_QUERIES = (b"\x1b]10;?\x07", b"\x1b]11;?\x07", b"\x1b[c")


def _elapsed_ms(started_ns):
    return (time.monotonic_ns() - started_ns) // 1_000_000


class TerminalQueryFilter:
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


def _new_terminal_output_path(directory):
    path = new_output_path(directory)
    declare_terminal_output(path)
    return path


@contextmanager
def _claimed_terminal_output(path):
    with claim_output_writes((path,)) as claim:
        claim.declare_terminal(path)
        yield


def truncation_marker(max_output_bytes):
    return f"\n[output truncated at {max_output_bytes} bytes]"


class ShellExecutor:
    def __init__(
        self, root, output_directory, *, timeout_seconds, max_output_bytes
    ):
        self._root = root
        self._output_directory = output_directory
        self._timeout_seconds = timeout_seconds
        self._max_output_bytes = max_output_bytes

    def reserve_output(self):
        return _new_terminal_output_path(self._output_directory)

    def execute(
        self,
        key,
        command,
        cancel,
        *,
        cwd=None,
        transform=None,
        output_path=None,
        timeout_seconds=None,
    ):
        started_ns = time.monotonic_ns()
        if timeout_seconds is None:
            timeout_seconds = self._timeout_seconds

        def result(status, **fields):
            return {"key": key, "status": status, **fields}

        def rejected(reason):
            return result(
                "error", reason=reason, elapsed_ms=_elapsed_ms(started_ns)
            )

        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(argument, str) for argument in command)
        ):
            return rejected("shell needs a non-empty string argument list")
        try:
            working_directory = resolve_cwd(self._root, cwd)
        except ValueError as error:
            return rejected(str(error))
        try:
            if output_path is None:
                output_path = _new_terminal_output_path(self._output_directory)
            with (
                _claimed_terminal_output(output_path),
                Path(output_path).open("ab", buffering=0) as output_stream,
            ):
                output, process, timed_out = _run_pty_command(
                    command,
                    working_directory,
                    timeout_seconds=timeout_seconds,
                    cancel=cancel,
                    emit=output_stream.write,
                )
        except (OSError, ValueError) as error:
            result = rejected(f"command failed: {error}")
            log.warning(
                "tool shell failed key=%s elapsed_ms=%d error=%s",
                key,
                result["elapsed_ms"],
                error,
            )
            return result
        elapsed_ms = _elapsed_ms(started_ns)
        if transform is not None:
            output = transform(output)
        recorded = {
            "elapsed_ms": elapsed_ms,
            "cwd": str(working_directory),
            "output_path": str(Path(output_path)),
        }
        if len(output) > self._max_output_bytes:
            recorded["max_output_bytes"] = self._max_output_bytes
        if timed_out:
            log.warning(
                "tool shell timed out key=%s pid=%d timeout=%s",
                key,
                process.pid,
                timeout_seconds,
            )
            return result(
                "timeout",
                reason=f"command exceeded {timeout_seconds} seconds",
                **recorded,
            )
        if cancel.is_cancelled:
            log.info("tool shell interrupted key=%s pid=%d", key, process.pid)
            return result("interrupted", **recorded)
        status = "ok" if process.returncode == 0 else "failed"
        log.info(
            "tool shell completed key=%s pid=%d status=%s exit_code=%d "
            "elapsed_ms=%d output_bytes=%d",
            key,
            process.pid,
            status,
            process.returncode,
            elapsed_ms,
            len(output),
        )
        return result(status, exit_code=process.returncode, **recorded)


def run_shell_command(
    command,
    shell_log,
    session_directory,
    *,
    max_output_bytes,
    emit,
    cancel,
    cwd=None,
):
    """Run a command the user typed, displaying output as it arrives.

    The command is not bounded in time: the user is present, watching it,
    and owns the interrupt. Its output is bounded the same way a model's
    is, and the whole output reaches the file either way. The count of
    bytes actually shown is returned so a replay can show the same ones.
    The display callback receives bytes; shell_log is a separate text copy.
    """
    output_path = _new_terminal_output_path(session_directory)
    directory = str(cwd) if isinstance(cwd, Path) else cwd
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    with (
        _claimed_terminal_output(output_path),
        output_path.open("ab") as output_log,
    ):
        consumer = ShellOutputConsumer(
            output_log, shell_log, decoder, emit, max_output_bytes
        )
        output, process, _ = _run_pty_command(
            ["zsh", "-c", command],
            None if directory is None else resolve_cwd(Path.cwd(), directory),
            timeout_seconds=None,
            cancel=cancel,
            emit=consumer,
        )
        tail = decoder.decode(b"", final=True)
        if tail:
            shell_log.write(tail)
            shell_log.flush()
    written = consumer.written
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


class ShellOutputConsumer:
    def __init__(self, output_log, shell_log, decoder, emit, max_output_bytes):
        self._output_log = output_log
        self._shell_log = shell_log
        self._decoder = decoder
        self._emit = emit
        self._max_output_bytes = max_output_bytes
        self.written = 0

    def __call__(self, chunk):
        self._output_log.write(chunk)
        self._output_log.flush()
        text = self._decoder.decode(chunk)
        self._shell_log.write(text)
        self._shell_log.flush()
        self.written = _display_bytes_within_budget(
            self._emit, chunk, self.written, self._max_output_bytes
        )


def _run_pty_command(command, cwd, *, timeout_seconds, cancel, emit):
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
    query_filter = TerminalQueryFilter()
    registration = ExitStack()
    try:
        environment = dict(os.environ)
        environment.update(NONINTERACTIVE_PAGER_ENVIRONMENT)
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
        registration.enter_context(
            cancel.blocking_on(ProcessGroup(process, signal.SIGINT))
        )
        while True:
            now = time.monotonic()
            new_size = _resize_pty(master, size)
            if new_size != size:
                size = new_size
                _signal_process_group(process, signal.SIGWINCH)
            if deadline is not None and now >= deadline and not timed_out:
                timed_out = True
                _signal_process_group(process, signal.SIGKILL)
            if cancel.is_cancelled:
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
        try:
            if process is not None:
                if process.poll() is None:
                    _signal_process_group(process, signal.SIGKILL)
                process.wait(timeout=SHELL_CLEANUP_GRACE_SECONDS)
        finally:
            registration.close()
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
        emit(chunk)
        return written + len(chunk)
    marker = f"{truncation_marker(max_output_bytes)}\n".encode()
    emit(chunk[:remaining] + marker)
    return max_output_bytes + 1
