import io
import threading

import pytest

from clive.input_history import InputHistory
from clive.session.loop import AiSession
from clive.session.loop import run_session
from clive.session.loop import SessionTimeouts
from clive.session.loop import SessionWorker
from clive.terminal.input import TerminalSubmission
from clive.worker_thread import Shutdown
from tests.session.test_activity import InputRenderer
from tests.session.test_loop import FakeAuth
from tests.session.test_loop import FakeModel


class LoginAuth(FakeAuth):
    def __init__(self):
        self.exchange_started = threading.Event()
        self.exchange_release = threading.Event()
        self.received_code = None

    def login(self, _visit, read_response):
        self.received_code = read_response("Authorization code: ")
        self.exchange_started.set()
        assert self.exchange_release.wait(timeout=1)


@pytest.mark.parametrize("background_completion", [False, True])
def test_login_waits_for_code_then_reports_token_exchange_work(
    session_owner,
    session_shutdown,
    tmp_path,
    make_history,
    background_completion,
):
    model = FakeModel()
    auth = LoginAuth()
    model.auth = auth
    output = io.StringIO()
    ai = AiSession(
        "primary",
        model,
        make_history(tmp_path / "history.jsonl"),
        primary=True,
        owner=session_owner,
    )

    def run(read_line, cancel, shell_cancel):
        run_session(
            io.BytesIO(),
            io.BytesIO(),
            io.BytesIO(),
            tmp_path,
            ai_sessions=[ai],
            input_history=InputHistory(),
            quiet=True,
            color=False,
            max_shell_output_bytes=10000,
            max_background_jobs=1,
            timeouts=SessionTimeouts(),
            read_line=read_line,
            read_selection=worker.read_selection,
            output=output,
            cancel=cancel,
            shell_cancel=shell_cancel,
            shutdown=session_shutdown,
        )

    with Shutdown() as shutdown:
        worker = SessionWorker(
            InputRenderer(), run, shutdown, shutdown_timeout_seconds=1
        )
        worker.submit(TerminalSubmission("/login"))
        worker.start()
        try:
            with worker._mailbox:
                assert worker._mailbox.wait_for(lambda: worker._selecting, 1)
            assert worker.activity_status() == "waiting"
            if background_completion:
                worker.background_completed("child")
                with worker._mailbox:
                    assert worker._mailbox.wait_for(
                        lambda: (
                            worker._selecting and worker._deferred_background
                        ),
                        1,
                    )
                assert not auth.exchange_started.is_set()
                assert worker.activity_status() == "waiting"
            worker.submit(TerminalSubmission("authorization-code"))
            assert auth.exchange_started.wait(timeout=1)
            assert auth.received_code == "authorization-code"
            assert worker.activity_status() == "working"
            worker.submit(TerminalSubmission("/exit"))
        finally:
            auth.exchange_release.set()
        assert worker.wait_finished(timeout=1)
        worker.raise_if_failed()
        assert "Signed in." in output.getvalue()
        assert model.inputs == []
