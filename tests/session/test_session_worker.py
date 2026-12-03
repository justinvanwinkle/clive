import curses
import tempfile
import threading

import pytest

from clive.session.loop import BackgroundReady
from clive.session.loop import NewSessionRequested
from clive.session.loop import RestartRequested
from clive.session.loop import SessionWorker
from clive.terminal.input import TerminalRenderer
from clive.terminal.input import TerminalSubmission
from clive.terminal.screen import TerminalScreen
from clive.worker_thread import Shutdown


class RecordingRenderer:
    def __init__(self):
        self.committed_submissions = []
        self.dependencies = []

    @property
    def commits(self):
        return len(self.committed_submissions)

    def wait_for(self, worker):
        self.dependencies.append(worker)

    def commit_submission(self, submission):
        self.committed_submissions.append(submission)


def _worker(run_session, shutdown=None, *, timeout=1):
    if shutdown is None:
        shutdown = Shutdown()
    renderer = RecordingRenderer()
    worker = SessionWorker(
        renderer, run_session, shutdown, shutdown_timeout_seconds=timeout
    )
    return worker, renderer, shutdown


def test_session_worker_hands_off_input_and_completes():
    received = []

    def run_session(read_line, _cancel, _shell_cancel):
        received.append(read_line("prompt"))

    worker, renderer, shutdown = _worker(run_session)
    worker.start()
    assert worker.wait_ready(timeout=1)
    assert not worker.abandon_request()

    worker.submit(TerminalSubmission("hello"))

    assert worker.wait_finished(timeout=1)
    assert received == ["hello"]
    assert renderer.commits == 1
    assert renderer.dependencies == [worker]
    assert worker.outcome() is None
    assert shutdown.failures() == []


def test_session_worker_waits_for_next_input_after_a_turn():
    received = []
    waiting = threading.Event()

    def run_session(read_line, _cancel, _shell_cancel):
        received.append(read_line("prompt"))
        waiting.set()
        received.append(read_line("prompt"))

    worker, renderer, shutdown = _worker(run_session)
    with shutdown:
        worker.start()
        assert worker.wait_ready(timeout=1)
        worker.submit(TerminalSubmission("first"))
        assert waiting.wait(timeout=1)
        assert not worker.wait_finished(timeout=0.1)
        worker.submit(TerminalSubmission("second"))
        assert worker.wait_finished(timeout=1)
        worker.raise_if_failed()
    assert received == ["first", "second"]
    assert renderer.commits == 2
    assert shutdown.failures() == []


def test_pending_messages_are_ordered_and_do_not_cancel_active_work():
    received = []
    first = TerminalSubmission("first")
    correction_one = TerminalSubmission("correction")
    correction_two = TerminalSubmission("correction")
    last = TerminalSubmission("last")

    def run_session(read_line, cancel, shell_cancel):
        received.append(read_line("prompt"))
        worker.submit(correction_one)
        worker.submit(correction_two)
        received.extend(worker.take_pending(str))
        assert not cancel.is_cancelled
        assert not shell_cancel.is_cancelled
        assert worker.take_pending(str) == []
        worker.submit(last)
        received.append(read_line("prompt"))

    worker, renderer, shutdown = _worker(run_session)
    with shutdown:
        worker.submit(first)
        worker.start()
        assert worker.wait_finished(timeout=1)
        worker.raise_if_failed()
    assert received == ["first", "correction", "correction", "last"]
    assert renderer.committed_submissions == [
        first,
        correction_one,
        correction_two,
        last,
    ]


def test_pending_input_does_not_overtake_a_command():
    received = []

    def message(line):
        return None if line.startswith("/") else line

    def run_session(read_line, _cancel, _shell_cancel):
        read_line("prompt")
        worker.submit(TerminalSubmission("first correction"))
        worker.submit(TerminalSubmission("/status"))
        worker.submit(TerminalSubmission("later correction"))
        received.extend(worker.take_pending(message))
        assert worker.take_pending(message) == []
        received.append(read_line("prompt"))
        received.extend(worker.take_pending(message))

    worker, renderer, shutdown = _worker(run_session)
    with shutdown:
        worker.submit(TerminalSubmission("start"))
        worker.start()
        assert worker.wait_finished(timeout=1)
        worker.raise_if_failed()
    assert received == ["first correction", "/status", "later correction"]
    assert renderer.commits == 4


def test_background_event_does_not_block_messages_or_lose_other_ai_notice():
    received = []

    def run_session(read_line, _cancel, _shell_cancel):
        read_line("prompt")
        worker.background_completed("secondary")
        worker.submit(TerminalSubmission("correction"))
        received.extend(worker.take_pending(str))
        worker.background_completed("primary")
        event = read_line("prompt")
        assert isinstance(event, BackgroundReady)
        assert event.ai_names == ("primary", "secondary")

    worker, renderer, shutdown = _worker(run_session)
    with shutdown:
        worker.submit(TerminalSubmission("start"))
        worker.start()
        assert worker.wait_finished(timeout=1)
        worker.raise_if_failed()
    assert received == ["correction"]
    assert renderer.commits == 2


@pytest.mark.parametrize("control", ["cancel", "shutdown", "restart", "eof"])
def test_pending_delivery_respects_cancellation_and_control_events(control):
    def run_session(read_line, _cancel, _shell_cancel):
        read_line("prompt")
        if control == "cancel":
            assert worker.abandon_request()
        elif control == "shutdown":
            worker.stop()
        elif control == "restart":
            worker.request_restart(repaint=True)
        else:
            worker.request_eof()
        if control != "shutdown":
            worker.submit(TerminalSubmission("later"))
        assert worker.take_pending(str) == []
        if control == "restart":
            with pytest.raises(RestartRequested):
                read_line("prompt")
        elif control == "cancel":
            assert read_line("prompt") == "later"
        else:
            with pytest.raises(EOFError):
                read_line("prompt")

    worker, _renderer, shutdown = _worker(run_session)
    with shutdown:
        worker.submit(TerminalSubmission("start"))
        worker.start()
        assert worker.wait_finished(timeout=1)
        worker.raise_if_failed()


def test_session_worker_shutdown_unblocks_idle_input():
    def run_session(read_line, _cancel, _shell_cancel):
        with pytest.raises(EOFError):
            read_line("prompt")

    worker, renderer, shutdown = _worker(run_session)
    worker.start()
    assert worker.wait_ready(timeout=1)

    shutdown.close()

    assert worker.wait_finished(timeout=0)
    assert renderer.commits == 0
    assert shutdown.failures() == []


def test_background_completion_wakes_idle_session_and_coalesces_ais():
    received = []

    def run_session(read_line, _cancel, _shell_cancel):
        received.append(read_line("prompt"))

    worker, renderer, shutdown = _worker(run_session)
    worker.background_completed("secondary")
    worker.background_completed("primary")
    worker.start()

    assert worker.wait_finished(timeout=1)
    assert len(received) == 1
    assert isinstance(received[0], BackgroundReady)
    assert received[0].ai_names == ("primary", "secondary")
    assert renderer.commits == 0
    assert shutdown.failures() == []


def test_session_worker_shutdown_cancels_active_provider_and_shell_work():
    active = threading.Event()
    provider_cancelled = threading.Event()
    shell_cancelled = threading.Event()

    def run_session(read_line, cancel, shell_cancel):
        read_line("prompt")
        cancel_request = cancel.cancel
        cancel_shell = shell_cancel.cancel

        def record_provider_cancel():
            cancel_request()
            provider_cancelled.set()

        def record_shell_cancel():
            cancel_shell()
            shell_cancelled.set()

        cancel.cancel = record_provider_cancel
        shell_cancel.cancel = record_shell_cancel
        active.set()
        assert provider_cancelled.wait(timeout=1)
        assert shell_cancelled.wait(timeout=1)

    worker, _renderer, shutdown = _worker(run_session)
    worker.start()
    assert worker.wait_ready(timeout=1)
    worker.submit(TerminalSubmission("work"))
    assert active.wait(timeout=1)

    shutdown.close()

    assert worker.wait_finished(timeout=0)
    assert shutdown.failures() == []


def test_session_worker_cancels_submit_to_execution_handoff():
    continue_work = threading.Event()
    cancellation_observed = threading.Event()

    def run_session(read_line, cancel, shell_cancel):
        read_line("prompt")
        assert continue_work.wait(timeout=1)
        if cancel.is_cancelled and shell_cancel.is_cancelled:
            cancellation_observed.set()

    worker, _renderer, _shutdown = _worker(run_session)
    worker.start()
    assert worker.wait_ready(timeout=1)

    worker.submit(TerminalSubmission("work"))
    assert worker.abandon_request()
    continue_work.set()

    assert worker.wait_finished(timeout=1)
    assert cancellation_observed.is_set()


def test_interrupted_turn_does_not_cancel_next_turn():
    first_turn_interrupted = threading.Event()
    second_turn_started = threading.Event()
    second_turn_cancelled = []

    def run_session(read_line, cancel, shell_cancel):
        original_reset = cancel.reset
        resets = []

        def record_reset():
            original_reset()
            resets.append(None)
            if len(resets) == 2:
                second_turn_started.set()

        cancel.reset = record_reset
        read_line("prompt")
        assert first_turn_interrupted.wait(timeout=1)
        assert cancel.is_cancelled
        read_line("prompt")
        second_turn_cancelled.append(
            cancel.is_cancelled or shell_cancel.is_cancelled
        )

    worker, _renderer, shutdown = _worker(run_session)
    with shutdown:
        worker.start()
        assert worker.wait_ready(timeout=1)
        worker.submit(TerminalSubmission("first"))
        assert worker.abandon_request()
        first_turn_interrupted.set()
        assert second_turn_started.wait(timeout=1)

        assert not worker.abandon_request()
        worker.submit(TerminalSubmission("second"))

        assert worker.wait_finished(timeout=1)
        worker.raise_if_failed()
    assert second_turn_cancelled == [False]
    assert shutdown.failures() == []


def test_session_worker_does_not_run_queued_input_after_stop():
    active = threading.Event()
    cancelled = threading.Event()
    received = []

    def run_session(read_line, cancel, _shell_cancel):
        received.append(read_line("prompt"))
        cancel.attach_socket(CancellationSocket(cancelled))
        active.set()
        assert cancelled.wait(timeout=1)
        with pytest.raises(EOFError):
            read_line("prompt")

    worker, _renderer, shutdown = _worker(run_session)
    worker.start()
    assert worker.wait_ready(timeout=1)
    worker.submit(TerminalSubmission("first"))
    assert active.wait(timeout=1)
    worker.submit(TerminalSubmission("must not run"))

    shutdown.close()

    assert received == ["first"]
    assert shutdown.failures() == []


@pytest.mark.parametrize("control", ["new", "restart"])
def test_session_worker_keeps_control_outcomes_out_of_failures(control):
    def run_session(read_line, _cancel, _shell_cancel):
        read_line("prompt")

    worker, _renderer, shutdown = _worker(run_session)
    worker.start()
    assert worker.wait_ready(timeout=1)

    if control == "new":
        worker.request_new_session()
    else:
        worker.request_restart(repaint=True)

    assert worker.wait_finished(timeout=1)
    outcome = worker.outcome()
    if control == "new":
        assert isinstance(outcome, NewSessionRequested)
    else:
        assert isinstance(outcome, RestartRequested)
        assert outcome.repaint
    assert shutdown.failures() == []


def test_session_worker_failure_is_archived():
    failure = RuntimeError("session failed")

    def run_session(_read_line, _cancel, _shell_cancel):
        raise failure

    worker, _renderer, shutdown = _worker(run_session)
    worker.start()

    assert not worker.wait_ready(timeout=1)
    assert worker.wait_finished(timeout=1)
    assert worker.failure() is failure
    assert shutdown.failures() == [("session-worker", failure)]


def test_session_worker_close_is_bounded_when_cancellation_cannot_reach_work():
    entered = threading.Event()
    release = threading.Event()

    def run_session(_read_line, _cancel, _shell_cancel):
        entered.set()
        release.wait(timeout=1)

    worker, _renderer, _shutdown = _worker(run_session, timeout=0.01)
    worker.start()
    assert entered.wait(timeout=1)

    worker.close()
    assert worker.is_alive()
    release.set()
    assert worker.wait_finished(timeout=1)


def test_session_worker_cannot_start_after_shutdown():
    shutdown = Shutdown()
    shutdown.begin()
    worker, _renderer, _shutdown = _worker(lambda *_arguments: None, shutdown)

    with pytest.raises(ValueError, match="shutdown has already begun"):
        worker.start()


def test_unstarted_session_worker_close_releases_renderer_dependency():
    worker, _renderer, _shutdown = _worker(lambda *_arguments: None)

    worker.close()

    assert worker.finished_event.is_set()


class CancellationSocket:
    def __init__(self, cancelled):
        self._cancelled = cancelled

    def shutdown(self, _how):
        self._cancelled.set()


def test_shutdown_keeps_renderer_open_for_session_worker_final_output(
    monkeypatch,
):
    monkeypatch.setattr(curses, "setupterm", lambda **_arguments: None)
    shutdown = Shutdown()
    active = threading.Event()
    cancelled = threading.Event()
    with tempfile.TemporaryFile() as stream:
        renderer = TerminalRenderer(
            stream=stream,
            shutdown=shutdown,
            operation_timeout_seconds=1,
            terminal_screen=TerminalScreen(stream),
        )

        def run_session(read_line, cancel, _shell_cancel):
            read_line("prompt")
            cancel.attach_socket(CancellationSocket(cancelled))
            active.set()
            assert cancelled.wait(timeout=1)
            renderer.write("final cancellation output")
            renderer.flush()

        worker = SessionWorker(
            renderer, run_session, shutdown, shutdown_timeout_seconds=1
        )
        renderer.start()
        worker.start()
        assert worker.wait_ready(timeout=1)
        submission = TerminalSubmission("")
        renderer.submit(submission)
        worker.submit(submission)
        assert active.wait(timeout=1)

        shutdown.close()

        assert worker.wait_finished(timeout=0)
        assert renderer.wait_finished(timeout=0)
        stream.seek(0)
        assert b"final cancellation output" in stream.read()


def test_renderer_wait_for_stuck_session_producer_is_bounded(monkeypatch):
    monkeypatch.setattr(curses, "setupterm", lambda **_arguments: None)
    shutdown = Shutdown()
    entered = threading.Event()
    release = threading.Event()
    with tempfile.TemporaryFile() as stream:
        renderer = TerminalRenderer(
            stream=stream,
            shutdown=shutdown,
            operation_timeout_seconds=0.01,
            terminal_screen=TerminalScreen(stream),
        )

        def run_session(_read_line, _cancel, _shell_cancel):
            entered.set()
            release.wait(timeout=1)

        worker = SessionWorker(
            renderer, run_session, shutdown, shutdown_timeout_seconds=0.01
        )
        renderer.start()
        worker.start()
        assert entered.wait(timeout=1)

        shutdown.close()

        assert renderer.is_alive()
        assert worker.is_alive()
        assert shutdown.failures() == []

        release.set()
        assert worker.wait_finished(timeout=1)
        renderer.close()
        assert renderer.wait_finished(timeout=1)
