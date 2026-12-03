import os
import sys
import tempfile
from contextlib import contextmanager

import pytest

from clive.providers.http import Cancellation
from clive.tools.process import run_process


class ObservedCancellation(Cancellation):
    def __init__(self):
        super().__init__()
        self.pid = None
        self.released = False

    @contextmanager
    def blocking_on(self, group):
        self.pid = group.pid
        try:
            with super().blocking_on(group):
                yield
        finally:
            self.released = True


@pytest.mark.parametrize("cancelled", [False, True])
def test_process_is_reaped_and_detached_after_stop(tmp_path, cancelled):
    cancel = ObservedCancellation()
    if cancelled:
        cancel.cancel()
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        outcome = run_process(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            tmp_path,
            stdout,
            stderr,
            timeout_seconds=1 if cancelled else 0.05,
            cancel=cancel,
        )

    assert outcome.timed_out is not cancelled
    assert outcome.exit_code < 0
    assert cancel.released
    assert cancel.pid is not None
    with pytest.raises(ChildProcessError):
        os.waitpid(cancel.pid, os.WNOHANG)


def test_process_start_error_is_not_reported_as_a_timeout(tmp_path):
    with (
        tempfile.TemporaryFile() as stdout,
        tempfile.TemporaryFile() as stderr,
        pytest.raises(FileNotFoundError),
    ):
        run_process(
            [str(tmp_path / "missing")],
            tmp_path,
            stdout,
            stderr,
            timeout_seconds=1,
            cancel=Cancellation(),
        )
