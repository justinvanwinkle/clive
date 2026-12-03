import io
from contextlib import redirect_stdout

import pytest

from clive.input_history import InputHistory
from clive.providers.http import Cancellation
from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.loop import _run_session_loop
from clive.session.loop import AiSession
from clive.session.loop import run_session
from clive.session.loop import SessionAis
from clive.session.loop import SessionTimeouts
from clive.terminal.output import PlainSessionOutput
from clive.worker_thread import Shutdown


class SessionOutput(PlainSessionOutput):
    supports_waiting = True

    def __init__(self):
        super().__init__(io.StringIO())
        self.waiting = False
        self.waited = False

    def begin_waiting(self, speed):
        del speed
        self.waiting = True
        self.waited = True

    def end_waiting(self):
        self.waiting = False

    def getvalue(self):
        return self._stream.getvalue()


class Auth:
    is_authenticated = True
    billing_mode = None

    def logout(self):
        message = "credential failure"
        raise OSError(message)


class Model:
    supports_cache_upgrade = False
    provider = "test"
    model = "test-model"
    reasoning_effort = None

    def __init__(self):
        self.auth = Auth()

    def model_names(self):
        return ()

    def stream_response(self, _items, cancel=None, *, instructions=None):
        del cancel, instructions
        yield {"type": "text", "text": "answer"}
        yield {"type": "content_end"}
        return {
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "answer"}],
                }
            ],
            "usage": {
                "input_tokens": 1,
                "output_tokens": 1,
                "input_tokens_details": {"cached_tokens": 0},
            },
        }


def test_session_output_survives_unrelated_stdout_capture(
    session_owner, tmp_path
):
    output = SessionOutput()
    unrelated = SessionOutput()
    lines = iter(("/status", "/logout", "question", "/exit"))
    history = ConversationHistory(HistoryStore(tmp_path / "conversation.jsonl"))
    try:
        with Shutdown() as shutdown, redirect_stdout(unrelated):
            _run_session_loop(
                io.StringIO(),
                io.BytesIO(),
                io.StringIO(),
                tmp_path,
                ais=SessionAis([
                    AiSession(
                        "primary",
                        Model(),
                        history,
                        primary=True,
                        owner=session_owner,
                    )
                ]),
                input_history=InputHistory(),
                quiet=False,
                color=False,
                pygments_style=None,
                max_shell_output_bytes=1000,
                max_background_jobs=1,
                read_line=lambda _: next(lines),
                git_root=tmp_path,
                timeouts=SessionTimeouts(
                    git_status_seconds=1, cache_upgrade_seconds=None
                ),
                shutdown=shutdown,
                output=output,
                shell_cancel=Cancellation(),
                cancel=Cancellation(),
                custom_commands={},
            )
        text = output.getvalue()
        assert "CLIVE" in text
        assert "authenticated" in text
        assert "credential failure" in text
        assert "answer" in text.splitlines()
        assert output.waited
        assert not output.waiting
        assert unrelated.getvalue() == ""
        assert not unrelated.waited
    finally:
        history.close()


@pytest.mark.parametrize("show_process", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
def test_one_shot_uses_supplied_plain_output(
    session_owner, session_shutdown, tmp_path, show_process, wrapped
):
    stream = io.StringIO()
    unrelated = io.StringIO()
    history = ConversationHistory(HistoryStore(tmp_path / "conversation.jsonl"))
    try:
        with redirect_stdout(unrelated):
            run_session(
                io.StringIO(),
                io.BytesIO(),
                io.StringIO(),
                tmp_path,
                ai_sessions=[
                    AiSession(
                        "primary",
                        Model(),
                        history,
                        primary=True,
                        owner=session_owner,
                    )
                ],
                quiet=True,
                color=False,
                max_shell_output_bytes=1000,
                max_background_jobs=1,
                initial_prompt="question",
                timeouts=SessionTimeouts(),
                show_process=show_process,
                output=PlainSessionOutput(stream) if wrapped else stream,
                shutdown=session_shutdown,
                input_history=InputHistory(),
            )
        assert "answer" in stream.getvalue().splitlines()
        assert unrelated.getvalue() == ""
    finally:
        history.close()
