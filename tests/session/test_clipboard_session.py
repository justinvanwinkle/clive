import io
import json

import pytest

from clive.constants import FILTER_RESULT_PRODUCER
from clive.input_history import InputHistory
from clive.providers.http import Cancellation
from clive.session.loop import _clipboard_command
from clive.session.loop import _record_tool_output
from clive.session.loop import _run_session_loop
from clive.session.loop import AiSession
from clive.session.loop import SessionAis
from clive.session.loop import SessionTimeouts
from clive.session.rendering import replay_transcript
from clive.tools.clipboard import CopyTool
from clive.tools.clipboard import PasteTool
from clive.tools.result import ToolResult
from clive.tools.tool import AICallableTool
from clive.worker_thread import Shutdown
from tests.tool_server import execute_tool


class Clipboard:
    def __init__(self):
        self.data = b"private clipboard bytes\x00\xff"

    def read(self):
        return self.data, "image/png"

    def copy(self, data, mime="text/plain"):
        del mime
        self.data = data
        return "test"


class NoRequests:
    provider = "test"
    model = "test"

    def __init__(self):
        self.auth = object()

    def stream_response(self, *_args, **_kwargs):
        pytest.fail("clipboard command must not initiate a model request")


def test_slash_paste_records_reference_and_copy_reuses_file(
    session_owner, tmp_path, history
):
    clipboard = Clipboard()
    paste = PasteTool(clipboard, tmp_path, max_bytes=1024)
    copy = CopyTool(clipboard, tmp_path, max_bytes=1024)
    transcript = io.BytesIO()
    output = io.StringIO()
    commands = iter(("/paste", '/copy --text "replacement"', "/exit"))
    with Shutdown() as shutdown:
        _run_session_loop(
            io.StringIO(),
            transcript,
            io.StringIO(),
            tmp_path,
            ais=SessionAis([
                AiSession(
                    "primary",
                    NoRequests(),
                    history,
                    primary=True,
                    owner=session_owner,
                )
            ]),
            input_history=InputHistory(),
            quiet=True,
            color=False,
            pygments_style=None,
            max_shell_output_bytes=1024,
            max_background_jobs=1,
            read_line=lambda _prompt: next(commands),
            timeouts=SessionTimeouts(),
            shutdown=shutdown,
            paste_command=paste,
            copy_command=copy,
            output=output,
            shell_cancel=Cancellation(),
            cancel=Cancellation(),
            custom_commands={},
        )
    files = list((tmp_path / "command_outputs").glob("*.png"))
    assert len(files) == 1
    assert files[0].read_bytes() == b"private clipboard bytes\x00\xff"
    assert "private clipboard bytes" not in output.getvalue()
    assert b"private clipboard bytes" not in transcript.getvalue()
    assert files[0].name in output.getvalue()
    assert files[0].name.encode() in transcript.getvalue()
    assert len(history.items()) == 2
    assert clipboard.data == b"replacement"
    result = execute_tool(
        copy, {"path": str(files[0]), "mime": "application/octet-stream"}
    )
    assert result.details["status"] == "ok"
    assert clipboard.data == files[0].read_bytes()


@pytest.mark.parametrize("command", ["/paste", "/copy --file missing.txt"])
def test_clipboard_command_error_is_readable_and_keeps_complete_history(
    session_owner, tmp_path, history, command
):
    class BrokenClipboard(Clipboard):
        def read(self):
            message = 'clipboard unavailable {"private":"paste-payload"}'
            raise RuntimeError(message)

    clipboard = BrokenClipboard()
    transcript = io.BytesIO()
    output = io.StringIO()
    commands = iter((command, "/exit"))
    with Shutdown() as shutdown:
        _run_session_loop(
            io.StringIO(),
            transcript,
            io.StringIO(),
            tmp_path,
            ais=SessionAis([
                AiSession(
                    "primary",
                    NoRequests(),
                    history,
                    primary=True,
                    owner=session_owner,
                )
            ]),
            input_history=InputHistory(),
            quiet=True,
            color=False,
            pygments_style=None,
            max_shell_output_bytes=1024,
            max_background_jobs=1,
            read_line=lambda _prompt: next(commands),
            timeouts=SessionTimeouts(),
            shutdown=shutdown,
            paste_command=PasteTool(clipboard, tmp_path, max_bytes=1024),
            copy_command=CopyTool(clipboard, tmp_path, max_bytes=1024),
            output=output,
            shell_cancel=Cancellation(),
            cancel=Cancellation(),
            custom_commands={},
        )

    shown = output.getvalue()
    assert '"error"' not in shown
    if command == "/paste":
        assert "clipboard unavailable" in shown
        assert "paste-payload" not in shown
        assert "paste-payload" in history.items()[0]["content"][0]["text"]
        assert b"paste-payload" in transcript.getvalue()
        journal = tmp_path / "prefix.log"
        journal.write_bytes(transcript.getvalue())
        replay = io.StringIO()
        replay_transcript(
            journal, color=False, pygments_style=None, stream=replay
        )
        assert "clipboard unavailable" in replay.getvalue()
        assert "paste-payload" not in replay.getvalue()
    else:
        assert "missing.txt" in shown
        assert "No such file" in shown


@pytest.mark.parametrize(
    "command",
    ["/paste extra", "/copy", "/copy --text x --file y", "/copy --unknown x"],
)
def test_invalid_slash_command_is_rejected(command):
    with pytest.raises(ValueError):
        _clipboard_command(command, object(), object())


def test_slash_copy_parser_preserves_empty_and_quoted_text():
    copy = object()
    tool, arguments = _clipboard_command('/copy --text ""', None, copy)
    assert tool is copy
    assert arguments == {"text": ""}
    _, arguments = _clipboard_command('/copy --file "a b"', None, copy)
    assert arguments == {"path": "a b"}


class DomainTool(AICallableTool):
    def __init__(self):
        super().__init__("domain", "Domain result", {"type": "object"})

    def from_dict(self, fields, inputs):
        pytest.fail("recording must not construct a tool")

    def execute(self, cancel=None, output_path=None):
        pytest.fail("recording must not execute the tool")

    def present(self, arguments, output):
        pytest.fail("a filter result must not reach the domain presenter")

    def model_output(self, arguments, output):
        pytest.fail("a filter result must not reach the domain serializer")


@pytest.mark.parametrize("status", ["ok", "failed"])
def test_recording_routes_filter_result_to_its_producer(
    tmp_path, history, status
):
    output_path = tmp_path / "command_outputs" / "filtered_output.log"
    output_path.parent.mkdir()
    output_path.write_bytes(b"not-for-echo")
    result = {
        "status": status,
        "result_producer": "filter",
        "output_path": str(output_path),
        "output_display": "reference",
        "bytes": 12,
    }
    transcript = io.BytesIO()
    terminal = io.StringIO()
    _record_tool_output(
        history,
        transcript,
        {
            "name": "domain",
            "call_id": "call-filter",
            "arguments": json.dumps({"ripgrep_filter": "needle"}),
        },
        ToolResult.from_details(result, failed=status != "ok")._replace(
            producer=FILTER_RESULT_PRODUCER
        ),
        tmp_path,
        color=True,
        pygments_style=None,
        path_display=None,
        arguments={"ripgrep_filter": "needle"},
        output=terminal,
        tool=DomainTool(),
    )
    assert json.loads(history.items()[0]["output"]) == result
    assert b"filtered_output.log" in transcript.getvalue()
    assert "filtered_output.log" in terminal.getvalue()
    assert "not-for-echo" not in terminal.getvalue()
