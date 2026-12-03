import io
import json

import pytest

from clive.session.tool_retention import record_retention
from clive.session.tool_retention import retention_reminder
from clive.session.tool_retention import RetentionTool
from clive.tools.result import ToolResult
from clive.tools.tool import AICallableTool
from tests.tool_server import execute_tool


def output(text="raw result"):
    return {"type": "function_call_output", "call_id": "call_1", "output": text}


def retained_output(history):
    return history.items()[0]["output"]


def decision(disposition, **extra):
    return {"call_id": "call_1", "disposition": disposition, **extra}


def test_reminder_lists_recent_calls_compactly():
    text = retention_reminder((("call_1", "fs", 123),))

    assert "Recent tool calls to triage" in text
    assert "call_id tool_name est_token_count" in text
    assert "call_1 fs 123" in text
    assert "alongside normal work" in text


def test_keep_preserves_raw_result(history):
    history.append(output())

    result = execute_tool(RetentionTool(history), decision("keep"))
    durable = result.durable

    assert result.details == {"status": "keep"}
    assert retained_output(history) == "raw result"
    assert durable is not None
    record_retention(history, io.BytesIO(), durable)
    assert history.compaction_entries()[-1].kind == "retention"
    assert "characterization" not in durable.item["content"][0]["text"]


def test_retention_is_a_concrete_ai_callable_tool(history):
    history.append(output())
    tool = RetentionTool(history)

    result = execute_tool(tool, decision("keep"))

    assert isinstance(tool, AICallableTool)
    assert tool.name == "tool_result_retention"
    assert json.loads(result.text) == {"status": "keep"}
    durable = result.durable
    assert durable is not None
    record_retention(history, io.BytesIO(), durable)
    assert history.compaction_entries()[-1].kind == "retention"


def test_invalid_retention_request_displays_its_error(history):
    tool = RetentionTool(history)
    arguments = {"call_id": "missing-call", "disposition": "keep"}
    result = execute_tool(tool, arguments)
    raw = result.text

    presentation = tool.present(arguments, result).render()

    assert result.failed
    assert "missing-call" in json.loads(raw)["error"]
    assert "missing-call" in presentation
    assert "unknown" in presentation
    assert '"error"' not in presentation


def test_malformed_retention_result_reports_error_without_payload(history):
    tool = RetentionTool(history)

    malformed = ToolResult('{"opaque":"encoded-data"')
    presentation = tool.present({}, malformed).render()

    assert "Invalid retention result" in presentation
    assert "encoded-data" not in presentation


def test_retention_does_not_display_json_summary_as_invocation(history):
    tool = RetentionTool(history)
    summary = '{"large_payload": "encoded-data"}'
    arguments = {"disposition": "summarize", "summary": summary}

    invocation = tool.render_invocation(arguments)

    assert summary not in invocation
    assert "Retention summary" in invocation


@pytest.mark.parametrize("legacy", [False, True])
def test_summarize_replaces_raw_result_with_durable_summary(
    tmp_path, make_history, legacy
):
    path = tmp_path / "conversation.jsonl"
    raw = output("very large raw result")
    if legacy:
        path.write_text(f"{json.dumps(raw)}\n", encoding="utf-8")
    history = make_history(path)
    if not legacy:
        history.append(raw)

    result = execute_tool(
        RetentionTool(history),
        decision("summarize", summary="three compiler errors"),
    )
    durable = result.durable
    assert durable is not None
    assert retained_output(history) == "very large raw result"
    record_retention(history, io.BytesIO(), durable)
    history.close()
    original_bytes = path.read_bytes()
    assert len(original_bytes.splitlines()) == 2
    history = make_history(path)

    assert result.details == {"status": "summarize"}
    assert "very large raw result" not in retained_output(history)
    assert "three compiler errors" in retained_output(history)
    assert history.compaction_entries()[-1].kind == "retention"
    assert "three compiler errors" in durable.item["content"][0]["text"]

    history.close()
    path.write_bytes(original_bytes[:-2])
    after_torn_append = make_history(path)
    assert after_torn_append.items() == (raw,)


@pytest.mark.parametrize(
    ("disposition", "raw_result", "message"),
    [
        ("drop", "irrelevant noise", "disposition must be keep or summarize"),
        ("summarize", "raw result", "summary is required"),
    ],
    ids=["unsupported-drop", "missing-summary"],
)
def test_invalid_decision_keeps_raw_result(
    history, disposition, raw_result, message
):
    history.append(output(raw_result))

    result = execute_tool(RetentionTool(history), decision(disposition))

    assert result.failed
    assert result.durable is None
    assert message in result.details["error"]
    assert result.failure_summary is not None
    assert message in result.failure_summary
    assert retained_output(history) == raw_result
