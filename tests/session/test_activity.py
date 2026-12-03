import threading

from clive.providers.http import Cancellation
from clive.session.background import BackgroundWork
from clive.session.loop import SessionWorker
from clive.terminal.input import TerminalSubmission
from clive.tools.result import ToolResult
from clive.worker_thread import Shutdown


class InputRenderer:
    def wait_for(self, worker):
        pass

    def commit_submission(self, submission):
        pass


def test_activity_tracks_queued_foreground_and_completed_work():
    entered = threading.Event()
    release = threading.Event()

    def run(read_line, _cancel, _shell_cancel):
        read_line("")
        entered.set()
        assert release.wait(timeout=1)

    with Shutdown() as shutdown:
        worker = SessionWorker(
            InputRenderer(), run, shutdown, shutdown_timeout_seconds=1
        )
        assert worker.activity_status() == "idle"
        worker.submit(TerminalSubmission("work"))
        assert worker.activity_status() == "working"
        worker.start()
        assert entered.wait(timeout=1)
        assert worker.activity_status() == "working"
        release.set()
        assert worker.wait_finished(timeout=1)
        assert worker.activity_status() == "idle"


def test_activity_keeps_running_background_jobs_active(tmp_path):
    entered = threading.Event()
    release = threading.Event()
    completed = threading.Event()

    def run_job(_cancel, _output_path):
        entered.set()
        assert release.wait(timeout=1)
        return ToolResult("result"), "success", 0

    with Shutdown() as shutdown:
        worker = SessionWorker(
            InputRenderer(),
            lambda *_args: None,
            shutdown,
            shutdown_timeout_seconds=1,
        )
        background = BackgroundWork(
            tmp_path,
            shutdown,
            shutdown_timeout_seconds=1,
            max_jobs=1,
            notify=lambda _ai: completed.set(),
        )
        worker.observe_background(background.has_pending)
        assert worker.activity_status() == "idle"
        background.start(
            "primary", "probe", run_job, cancellation=Cancellation()
        )
        assert entered.wait(timeout=1)
        assert worker.activity_status() == "working"
        release.set()
        assert completed.wait(timeout=1)
        assert background.completed_jobs()
        assert worker.activity_status() == "idle"


def test_activity_selection_wait_yields_to_independent_work():
    background_active = threading.Event()

    def run(read_line, _cancel, _shell_cancel):
        read_line("")
        assert worker.read_selection("") == "selection"

    with Shutdown() as shutdown:
        worker = SessionWorker(
            InputRenderer(), run, shutdown, shutdown_timeout_seconds=1
        )
        worker.observe_background(background_active.is_set)
        worker.submit(TerminalSubmission("command"))
        worker.start()
        with worker._mailbox:
            assert worker._mailbox.wait_for(lambda: worker._selecting, 1)
        assert worker.activity_status() == "waiting"
        background_active.set()
        assert worker.activity_status() == "working"
        background_active.clear()
        assert worker.activity_status() == "waiting"
        worker.submit(TerminalSubmission("selection"))
        assert worker.wait_finished(timeout=1)
