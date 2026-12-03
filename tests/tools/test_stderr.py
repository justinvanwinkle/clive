import io

import pytest

from clive.providers.http import Cancellation
from clive.tools.stderr import StderrTool
from tests.tool_server import execute_tool


@pytest.mark.parametrize(
    ("text", "written"),
    [
        ("Working on <&> café", "Working on <&> café\n"),
        ("Already terminated\n", "Already terminated\n"),
        ("Two lines\nremain exact", "Two lines\nremain exact\n"),
    ],
)
def test_stderr_writes_verbatim_and_flushes(tmp_path, text, written):
    path = tmp_path / "stderr"
    with path.open("w", encoding="utf-8") as stream:
        result = StderrTool(stream, text=text).execute(Cancellation())
        assert not result.failed
        assert result.details["status"] == "ok"
        assert path.read_text(encoding="utf-8") == written


@pytest.mark.parametrize(
    "arguments", [{}, {"text": ""}, {"text": 4}, {"text": None}]
)
def test_stderr_rejects_invalid_text_without_writing(arguments):
    stream = io.StringIO()
    result = execute_tool(StderrTool(stream), arguments)
    assert result.failed
    assert stream.getvalue() == ""


def test_stderr_cancelled_call_does_not_write():
    stream = io.StringIO()
    cancel = Cancellation()
    cancel.cancel()
    result = StderrTool(stream, text="not delivered").execute(cancel)
    assert result.failed
    assert stream.getvalue() == ""


def test_stderr_write_failure_is_reported(tmp_path):
    path = tmp_path / "stderr"
    path.write_text("unchanged", encoding="utf-8")
    with path.open("r", encoding="utf-8") as stream:
        result = StderrTool(stream, text="cannot write").execute(Cancellation())
    assert result.failed
    assert path.read_text(encoding="utf-8") == "unchanged"
