import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from clive.input_history import InputHistory
from clive.providers.http import Cancellation
from clive.providers.http import RequestCancelled
from clive.session.history import message_item
from clive.session.loop import _run_session_loop
from clive.session.loop import AiSession
from clive.session.loop import NewSessionRequested
from clive.session.loop import RestartRequested
from clive.session.loop import SessionAis
from clive.session.loop import SessionTimeouts
from clive.session.loop import SessionWorker
from clive.terminal.input import TerminalSubmission
from clive.terminal.output import PlainSessionOutput
from clive.worker_thread import Shutdown


class RecoveringAuth:
    billing_mode = None

    def __init__(self, operation, error):
        self._operation = operation
        self._error = error

    def login(self, _visit, _read_line):
        self._fail("/login")

    def logout(self):
        self._fail("/logout")

    @property
    def is_authenticated(self):
        self._fail("/status")
        return True

    def _fail(self, operation):
        if operation == self._operation:
            raise self._error


class AnsweringModel:
    supports_cache_upgrade = False
    provider = "test"
    model = "test"

    def __init__(self, auth):
        self.auth = auth
        self.requests = []

    def stream_response(self, items, cancel=None, *, instructions=None):
        del cancel
        recorded = list(items)
        if instructions:
            recorded = [message_item("developer", instructions), *recorded]
        self.requests.append(recorded)
        yield {"type": "text", "text": "still working"}
        yield {"type": "content_end"}
        return {
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": "still working"}
                    ],
                }
            ],
            "usage": {
                "input_tokens": 1,
                "output_tokens": 1,
                "input_tokens_details": {"cached_tokens": 0},
            },
        }


@pytest.fixture
def run_operations(session_owner, tmp_path, history):
    def run(lines, *, auth=None, doctor=None, read_line=None):
        inputs = iter(lines)
        model = AnsweringModel(auth or RecoveringAuth(None, None))
        with Shutdown() as shutdown:
            _run_session_loop(
                io.StringIO(),
                io.BytesIO(),
                io.StringIO(),
                tmp_path,
                ais=SessionAis([
                    AiSession(
                        "primary",
                        model,
                        history,
                        primary=True,
                        owner=session_owner,
                    )
                ]),
                input_history=InputHistory(),
                quiet=True,
                color=False,
                pygments_style=None,
                max_shell_output_bytes=1000,
                max_background_jobs=1,
                read_line=read_line or (lambda _prompt: next(inputs)),
                timeouts=SessionTimeouts(),
                shutdown=shutdown,
                doctor=doctor,
                shell_cancel=Cancellation(),
                cancel=Cancellation(),
                output=PlainSessionOutput(sys.stdout),
                custom_commands={},
            )
        return model

    return run


@pytest.mark.parametrize("command", ["/login", "/logout", "/status"])
@pytest.mark.parametrize(
    ("error_type", "arguments"),
    [
        (OSError, ("credential storage failed",)),
        (TimeoutError, ("authentication timed out",)),
        (subprocess.CalledProcessError, (1, ("claude", "auth"))),
        (RuntimeError, ("unexpected authentication failure",)),
    ],
)
def test_auth_failure_preserves_session_and_next_turn(
    run_operations, history, capsys, command, error_type, arguments
):
    error = error_type(*arguments)
    model = run_operations(
        ["before", command, "continue", "/exit"],
        auth=RecoveringAuth(command, error),
    )
    assert len(model.requests) == 2
    assert model.requests[1][-1]["content"][0]["text"] == (
        "<user>continue</user>"
    )
    assert len(history.items()) == 4
    request = model.requests[1]
    first_original = request.index(history.items()[0])
    assert request[first_original : first_original + 2] == list(
        history.items()[:2]
    )
    directory_context = [
        item
        for item in request[:first_original]
        if item.get("role") == "developer"
    ]
    assert str(Path.cwd()) in json.dumps(directory_context)
    output = capsys.readouterr().out
    assert str(error) in output
    assert "still working" in output
    assert "Signed in." not in output
    assert "Signed out." not in output


class FailingDoctor:
    def check_all(self):
        message = "diagnostic service failed"
        raise OSError(message)


def test_doctor_failure_returns_to_prompt(run_operations, capsys):
    model = run_operations(
        ["/doctor", "continue", "/exit"], doctor=FailingDoctor()
    )
    assert len(model.requests) == 1
    assert "diagnostic service failed" in capsys.readouterr().out


def test_shell_setup_failure_returns_to_prompt(
    run_operations, tmp_path, capsys
):
    (tmp_path / "command_outputs").write_text("not a directory")
    model = run_operations(["!echo unreachable", "continue", "/exit"])
    assert len(model.requests) == 1
    assert "command_outputs" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("command", "signal"),
    [("/restart", RestartRequested), ("/new", NewSessionRequested)],
)
def test_session_control_signal_propagates(run_operations, command, signal):
    with pytest.raises(signal):
        run_operations([command])


def test_system_exit_from_operation_is_not_suppressed(run_operations):
    with pytest.raises(SystemExit):
        run_operations(["/login"], auth=RecoveringAuth("/login", SystemExit(7)))


@pytest.mark.parametrize("error_type", [KeyboardInterrupt, RequestCancelled])
def test_interrupted_operation_returns_to_prompt(
    run_operations, capsys, error_type
):
    model = run_operations(
        ["/login", "continue", "/exit"],
        auth=RecoveringAuth("/login", error_type()),
    )
    assert len(model.requests) == 1
    assert "interrupted" in capsys.readouterr().out


class QuietRenderer:
    def wait_for(self, _worker):
        pass

    def commit_submission(self, submission):
        pass


def test_interactive_worker_keeps_running_after_command_error(run_operations):
    models = []

    def run_worker(read_line, _cancel, _shell_cancel):
        models.append(
            run_operations(
                [],
                read_line=read_line,
                auth=RecoveringAuth("/logout", OSError("credential failure")),
            )
        )

    with Shutdown() as shutdown:
        worker = SessionWorker(
            QuietRenderer(), run_worker, shutdown, shutdown_timeout_seconds=2
        )
        for line in ("/logout", "continue", "/exit"):
            worker.submit(TerminalSubmission(line))
        worker.start()
        assert worker.wait_finished(2)
        worker.raise_if_failed()
        assert shutdown.failures() == []
    assert len(models[0].requests) == 1
