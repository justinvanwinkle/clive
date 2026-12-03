import io
import threading
from contextlib import closing

import pytest

from clive.input_history import InputHistory
from clive.providers.http import Cancellation
from clive.providers.http import RequestCancelled
from clive.session.loop import AiSession
from clive.session.loop import BackgroundReady
from clive.session.loop import run_session
from clive.session.loop import SessionTimeouts
from clive.session.loop import SessionWorker
from clive.session.ownership import ResourceOwner
from clive.terminal.input import TerminalSubmission
from clive.worker_thread import Shutdown
from tests.session.test_loop import FakeModel


class McpServers:
    def __init__(self, *, browser_login=True, failure=None):
        self._browser_login = browser_login
        self._failure = failure
        self.authenticated = False
        self.reconnected = False
        self.received_cancel = None
        self._status = {
            "name": "atlassian",
            "type": "remote",
            "status": "failed",
            "error": "initialization timed out",
        }

    def server_statuses(self):
        return [dict(self._status)]

    def supports_browser_login(self, server):
        assert server == "atlassian"
        return self._browser_login

    def reconnect(self, server, cancel=None):
        result = self._connect(server, cancel)
        self.reconnected = True
        return result

    def authenticate(self, server, cancel=None):
        result = self._connect(server, cancel)
        self.authenticated = True
        return result

    def _connect(self, server, cancel):
        assert server == "atlassian"
        self.received_cancel = cancel
        if self._failure is not None:
            raise self._failure
        self._status = {**self._status, "status": "connected"}
        self._status.pop("error", None)
        return dict(self._status)


def command_session(tmp_path, service, *lines):
    with (
        Shutdown() as session_shutdown,
        closing(ResourceOwner()) as session_owner,
    ):
        model = FakeModel()
        output = io.StringIO()
        inputs = iter((*lines, "/exit"))
        cancel = Cancellation()
        history = []
        run_session(
            io.BytesIO(),
            io.BytesIO(),
            io.BytesIO(),
            tmp_path,
            ai_sessions=[
                AiSession(
                    "primary", model, history, primary=True, owner=session_owner
                )
            ],
            input_history=InputHistory(),
            quiet=True,
            color=False,
            mcp_service=service,
            max_shell_output_bytes=10000,
            max_background_jobs=1,
            timeouts=SessionTimeouts(),
            read_line=lambda _prompt: next(inputs),
            output=output,
            cancel=cancel,
            shutdown=session_shutdown,
        )
        assert model.inputs == []
        assert history == []
        return output.getvalue(), cancel


def test_mcp_reconnect_recovers_selected_server_without_model_request(tmp_path):
    service = McpServers()
    text, cancel = command_session(tmp_path, service, "/mcp", "1", "1")

    assert service.reconnected
    assert not service.authenticated
    assert service.received_cancel is cancel
    assert "initialization timed out" in text
    assert "atlassian: connected" in text


def test_mcp_browser_login_uses_explicit_authentication(tmp_path):
    service = McpServers()
    _text, cancel = command_session(tmp_path, service, "/mcp", "1", "2")

    assert service.authenticated
    assert not service.reconnected
    assert service.received_cancel is cancel


@pytest.mark.parametrize("selections", [("",), ("unknown",), ("1", "")])
def test_mcp_abandoned_selection_leaves_server_unchanged(tmp_path, selections):
    service = McpServers()
    command_session(tmp_path, service, "/mcp", *selections)

    assert service.server_statuses()[0]["status"] == "failed"
    assert not service.reconnected
    assert not service.authenticated


def test_mcp_static_credentials_do_not_offer_browser_login(tmp_path):
    service = McpServers(browser_login=False)
    text, _cancel = command_session(tmp_path, service, "/mcp", "1", "2")

    assert not service.authenticated
    assert not service.reconnected
    assert "Browser login" not in text


def test_mcp_failure_reports_error_and_allows_next_command(tmp_path):
    service = McpServers(failure=RuntimeError("OAuth exchange rejected"))
    text, _cancel = command_session(
        tmp_path, service, "/mcp", "1", "2", "/mcp", ""
    )

    assert "OAuth exchange rejected" in text
    assert not service.authenticated
    assert service.server_statuses()[0]["status"] == "failed"


def test_mcp_errors_are_readable_without_structured_payloads(tmp_path):
    service = McpServers(
        failure=RuntimeError('OAuth rejected {"secret":"private-auth"}')
    )
    service._status["error"] = (
        'initialization timed out {"icon":"data:image/png;base64,private-icon"}'
    )

    text, _cancel = command_session(
        tmp_path, service, "/mcp", "1", "2", "/mcp", ""
    )

    assert "initialization timed out" in text
    assert "OAuth rejected" in text
    assert "private-auth" not in text
    assert "private-icon" not in text
    assert '"secret"' not in text
    assert '"icon"' not in text


def test_mcp_server_and_status_labels_do_not_show_structured_data(tmp_path):
    service = McpServers()
    service._status["name"] = 'atlassian {"private":"server-payload"}'
    service._status["status"] = 'failed {"private":"status-payload"}'

    text, _cancel = command_session(tmp_path, service, "/mcp", "")

    assert "atlassian" in text
    assert "failed" in text
    assert "server-payload" not in text
    assert "status-payload" not in text


def test_mcp_cancelled_action_returns_to_command_input(tmp_path):
    service = McpServers(failure=RequestCancelled())
    text, _cancel = command_session(
        tmp_path, service, "/mcp", "1", "2", "/mcp", ""
    )

    assert "interrupted" in text
    assert not service.authenticated
    assert service.server_statuses()[0]["status"] == "failed"


def test_mcp_unavailable_service_does_not_request_model(tmp_path):
    text, _cancel = command_session(tmp_path, None, "/mcp")

    assert "MCP management is unavailable" in text


class Renderer:
    def wait_for(self, _worker):
        pass

    def commit_submission(self, submission):
        pass


def test_mcp_selection_interrupt_returns_without_consuming_next_input():
    selecting = threading.Event()
    interrupted = threading.Event()
    received = []

    def run_worker(read_line, _cancel, _shell_cancel):
        assert read_line("") == "/mcp"
        selecting.set()
        try:
            worker.read_selection("")
        except KeyboardInterrupt:
            interrupted.set()
        received.append(read_line(""))

    with Shutdown() as shutdown:
        worker = SessionWorker(
            Renderer(), run_worker, shutdown, shutdown_timeout_seconds=1
        )
        worker.submit(TerminalSubmission("/mcp"))
        worker.start()
        assert selecting.wait(1)
        assert worker.abandon_request()
        assert interrupted.wait(1)
        worker.submit(TerminalSubmission("after interruption"))
        assert worker.wait_finished(1)
        worker.raise_if_failed()

    assert received == ["after interruption"]


def test_mcp_selection_defers_background_completion_to_main_reader():
    received = []

    def run_worker(read_line, _cancel, _shell_cancel):
        assert read_line("") == "/mcp"
        worker.background_completed("child")
        assert worker.read_selection("") is None
        received.append(read_line(""))

    with Shutdown() as shutdown:
        worker = SessionWorker(
            Renderer(), run_worker, shutdown, shutdown_timeout_seconds=1
        )
        worker.submit(TerminalSubmission("/mcp"))
        worker.start()
        assert worker.wait_finished(1)
        worker.raise_if_failed()

    assert len(received) == 1
    assert isinstance(received[0], BackgroundReady)
    assert received[0].ai_names == ("child",)
