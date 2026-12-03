import io
import os
import shutil
import signal
import subprocess
import tempfile
from contextlib import suppress
from typing import NamedTuple


class ProcessGroup:
    def __init__(self, process, interrupt_signal):
        self.pid = process.pid
        self._interrupt_signal = interrupt_signal

    def interrupt(self):
        self._signal(self._interrupt_signal)

    def kill(self):
        self._signal(signal.SIGKILL)

    def _signal(self, sig):
        with suppress(ProcessLookupError):
            os.killpg(self.pid, sig)


class ProcessOutcome(NamedTuple):
    exit_code: int
    timed_out: bool


def run_process(
    command,
    root,
    stdout,
    stderr,
    *,
    timeout_seconds,
    cancel,
    interrupt_signal=signal.SIGINT,
    stdin=subprocess.DEVNULL,
):
    process = subprocess.Popen(
        command,
        cwd=root,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        start_new_session=True,
    )
    group = ProcessGroup(process, interrupt_signal)
    timed_out = False
    try:
        with cancel.blocking_on(group):
            process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        if process.returncode is None:
            group.kill()
            process.wait(timeout=timeout_seconds)
    return ProcessOutcome(process.returncode, timed_out)


def record_process(command, root, output_path, *, timeout_seconds, cancel):
    with output_path.open("w+b") as stdout, tempfile.TemporaryFile() as stderr:
        outcome = run_process(
            command,
            root,
            stdout,
            stderr,
            timeout_seconds=timeout_seconds,
            cancel=cancel,
        )
        stdout.seek(0, os.SEEK_END)
        stderr.seek(0)
        first_line = stderr.readline(io.DEFAULT_BUFFER_SIZE + 1)
        if first_line:
            stdout.write(b"\n[stderr]\n")
            stderr.seek(0)
            shutil.copyfileobj(stderr, stdout)
        return outcome, stdout.tell(), first_line
