import io
import json
import sys
from pathlib import Path

import pytest

from clive.constants import RIPGREP_FILTER_FIELD
from clive.output_artifacts import new_output_path
from clive.output_artifacts import record_output
from clive.providers.http import Cancellation
from clive.session.rendering import command_output_reference
from clive.session.rendering import display_xml
from clive.session.rendering import replay_transcript
from clive.session.rendering import tool_call_display_message
from clive.session.rendering import tool_presentation_journal_message
from clive.session.rendering import tool_result_display
from clive.session.rendering import XmlTerminalFilter
from clive.tool_expectation import evaluate_result
from clive.tools.result import ToolResult
from clive.tools.result_filter import ToolResultFilter
from clive.tools.tool import AICallableTool


def owned_result(details):
    return ToolResult.from_details(
        details, failed=details["status"] != "ok"
    )._replace(artifact_path=details["output_path"])


class OutputTool(AICallableTool):
    def __init__(self):
        super().__init__("paste", "Read clipboard.", {"type": "object"})

    def from_dict(self, fields, inputs):
        return OutputTool()

    def execute(self, cancel=None, output_path=None):
        return ToolResult.from_details({})


def saved_result(tmp_path, payload=b"secret\x1b[31m\x00\xff"):
    path = new_output_path(tmp_path)
    path.write_bytes(payload)
    return {
        "status": "ok",
        "output_path": str(path),
        "output_display": "reference",
        "bytes": len(payload),
        "mime": "application/octet-stream",
    }


def test_accepted_expectation_does_not_expand_reference_output(tmp_path):
    result = saved_result(tmp_path)
    evaluated = evaluate_result(
        {"expected_bytes": 100},
        owned_result(result),
        tmp_path,
        elapsed_seconds=0.1,
        deadline_expired=False,
    )

    assert json.loads(evaluated.text) == result


def test_rejected_expectation_measures_payload_without_echo(tmp_path):
    result = saved_result(tmp_path, b"sensitive" * 2000)
    evaluated = evaluate_result(
        {"expected_bytes": 0},
        owned_result(result),
        tmp_path,
        elapsed_seconds=0.1,
        deadline_expired=False,
    )

    rejection = json.loads(evaluated.text)["rejected_tool_result"]
    assert rejection["actual"]["bytes"] == 18000
    assert rejection["output_file"].endswith(Path(result["output_path"]).name)
    assert "sensitive" not in evaluated.text


@pytest.mark.parametrize("color", [True, False])
@pytest.mark.parametrize("status", ["ok", "error", "failed", "timeout"])
@pytest.mark.parametrize("resolved", [True, False])
def test_reference_output_stays_quiet_live_and_replayed(
    tmp_path, color, status, resolved
):
    result = saved_result(tmp_path)
    result.update(status=status, reason="clipboard transfer failed")
    if resolved:
        fragment = tool_result_display(OutputTool(), {}, owned_result(result))
    else:
        fragment = tool_call_display_message("paste", json.dumps(result))
    assert fragment is not None
    assert "<command-output" not in fragment
    assert '<ref type="file"' in fragment
    if status != "ok":
        assert "clipboard transfer failed" in fragment
    live = io.StringIO()
    display_xml(fragment, color, None, tmp_path, output=live)
    transcript = tmp_path / "prefix.log"
    transcript.write_text(tool_presentation_journal_message(fragment, fragment))
    replay = io.StringIO()
    replay_transcript(transcript, color, None, replay)

    for text in (live.getvalue(), replay.getvalue()):
        assert "secret" not in text
        assert Path(result["output_path"]).name in text


@pytest.mark.parametrize("fails", [False, True])
def test_filter_preserves_reference_policy_for_both_artifacts(tmp_path, fails):
    source = saved_result(tmp_path, b"sensitive\n")
    script = tmp_path / "filter.py"
    script.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "sys.stdout.buffer.write(Path(sys.argv[-1]).read_bytes())\n"
        f"raise SystemExit({2 if fails else 0})\n"
    )

    def command():
        return [sys.executable, str(script)]

    filters = ToolResultFilter(
        tmp_path,
        tmp_path,
        json_query_command=command,
        json_query_timeout_seconds=2,
        max_json_query_output_bytes=1000,
        ripgrep_command=command,
        ripgrep_timeout_seconds=2,
        max_ripgrep_output_bytes=1000,
    )
    output = filters.apply(
        owned_result(source), RIPGREP_FILTER_FIELD, "sensitive", Cancellation()
    )
    result = json.loads(output.text)
    assert result["output_display"] == "reference"
    assert result["raw_output_path"] == source["output_path"]
    assert result["output_path"] != source["output_path"]
    assert Path(result["output_path"]).read_bytes() == b"sensitive\n"
    rendered = OutputTool().present({}, output).render()
    assert "<command-output" not in rendered
    assert rendered.count('<ref type="file"') == 2


@pytest.mark.parametrize("color", [True, False])
def test_copy_invocation_fallback_does_not_echo_text(color):
    stream = io.StringIO()
    display_xml(
        '<call name="copy">'
        '{"text":"private clipboard text","key":"copy-answer"}</call>',
        color=color,
        pygments_style=None,
        output=stream,
    )
    assert "private clipboard text" not in stream.getvalue()
    assert "22" in stream.getvalue()


def test_plain_copy_redaction_is_independent_of_stream_boundaries():
    document = (
        '<response>Before</response><call name="copy">'
        '{"text":"private clipboard text","key":"copy-answer"}</call>'
        "<response>After</response>"
    )
    for split in range(len(document) + 1):
        stream = io.StringIO()
        with XmlTerminalFilter(
            color=False, pygments_style=None, stream=stream
        ) as rendering:
            rendering.feed(document[:split])
            rendering.feed(document[split:])
        text = stream.getvalue()
        assert "private clipboard text" not in text
        assert "22" in text
        assert text.startswith("Before")
        assert text.endswith("After\n")


def test_plain_incomplete_copy_does_not_echo_partial_arguments():
    stream = io.StringIO()
    with XmlTerminalFilter(
        color=False, pygments_style=None, stream=stream
    ) as rendering:
        rendering.feed('<call name="copy">{"text":"private')
    assert "private" not in stream.getvalue()
    assert "incomplete" in stream.getvalue()


def test_binary_artifact_never_replays_as_terminal_bytes(tmp_path):
    result = record_output(
        tmp_path, b"SECRET\xff\x00", kind="binary", mime="application/example"
    )
    stream = io.StringIO()
    display_xml(
        command_output_reference(result["output_path"]),
        color=True,
        pygments_style=None,
        base_directory=tmp_path,
        output=stream,
    )
    assert "SECRET" not in stream.getvalue()
    assert "application/example" in stream.getvalue()
