import logging
import os
import secrets
import signal
import subprocess
import threading
from contextlib import suppress
from pathlib import Path

from clive.constants import COMMAND_OUTPUT_DIRECTORY
from clive.constants import ID_ALPHABET
from clive.constants import ID_LENGTH

DEFAULT_SHELL_TIMEOUT_SECONDS = 120
DEFAULT_MAX_SHELL_OUTPUT_BYTES = 200_000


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
        logging.getLogger(__name__).info("shell cancellation requested")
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
        logger = logging.getLogger(__name__)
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
        with subprocess.Popen(
            command,
            cwd=self._root,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        ) as process:
            logger.info("tool shell started key=%s pid=%d", key, process.pid)
            if cancel is not None:
                cancel.attach(process)
            try:
                output, _ = process.communicate(timeout=self._timeout_seconds)
            except subprocess.TimeoutExpired:
                logger.warning(
                    "tool shell timed out key=%s pid=%d timeout=%s",
                    key,
                    process.pid,
                    self._timeout_seconds,
                )
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                output, _ = process.communicate()
                return {
                    "key": key,
                    "status": "timeout",
                    "reason": (
                        f"command exceeded {self._timeout_seconds} seconds"
                    ),
                    **self._recorded(output),
                }
            finally:
                if cancel is not None:
                    cancel.detach(process)
        if cancel is not None and cancel.is_cancelled:
            logger.info(
                "tool shell interrupted key=%s pid=%d", key, process.pid
            )
            return {
                "key": key,
                "status": "interrupted",
                **self._recorded(output),
            }
        status = "ok" if process.returncode == 0 else "failed"
        logger.info(
            "tool shell completed key=%s pid=%d status=%s exit_code=%d "
            "output_bytes=%d",
            key,
            process.pid,
            status,
            process.returncode,
            len(output.encode("utf-8")),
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
        output_path.write_text(output, encoding="utf-8")
        clipped, truncated = bounded_output(output, self._max_output_bytes)
        displayed_bytes = min(
            len(output.encode("utf-8")), self._max_output_bytes
        )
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
    logger = logging.getLogger(__name__)
    output_path = new_output_path(session_directory)
    written = 0
    with output_path.open("a", encoding="utf-8") as output_log:
        with subprocess.Popen(
            ["zsh", "-c", command],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        ) as process:
            logger.info("user shell started pid=%d", process.pid)
            if cancel is not None:
                cancel.attach(process)
            try:
                assert process.stdout is not None
                for output_line in process.stdout:
                    output_log.write(output_line)
                    output_log.flush()
                    shell_log.write(output_line)
                    shell_log.flush()
                    written = _display_within_budget(
                        emit, output_line, written, max_output_bytes
                    )
                truncated = written > max_output_bytes
                displayed = max_output_bytes if truncated else written
                exit_code = process.wait()
                logger.info(
                    "user shell completed pid=%d exit_code=%d "
                    "output_bytes=%d displayed_bytes=%d truncated=%s",
                    process.pid,
                    exit_code,
                    output_path.stat().st_size,
                    displayed,
                    truncated,
                )
                return exit_code, output_path, displayed, truncated
            finally:
                if cancel is not None:
                    cancel.detach(process)


def _display_within_budget(emit, line, written, max_output_bytes):
    """Emit a line until the budget is spent, then the marker once."""
    if written > max_output_bytes:
        return written
    remaining = max_output_bytes - written
    encoded = line.encode("utf-8")
    if len(encoded) <= remaining:
        emit(line)
        return written + len(encoded)
    clipped = encoded[:remaining].decode("utf-8", errors="ignore")
    emit(f"{clipped}{truncation_marker(max_output_bytes)}\n")
    return max_output_bytes + 1
