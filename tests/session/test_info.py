import json

import pytest

from clive.providers.http import Cancellation
from clive.session.info import CompactionHistory
from clive.session.info import SessionInfo
from clive.session.info import SessionInfoTool
from clive.tools.catalog import ToolCatalog
from clive.tools.result import ToolResult
from tests.tool_server import run_tool


class Usage:
    def ai_names(self):
        return ("primary",)

    def totals(self, ai_name):
        assert ai_name == "primary"
        return {
            "input_tokens": 12,
            "cached_tokens": 4,
            "cache_write_tokens": 2,
            "output_tokens": 3,
        }


class FakeModelClient:
    def __init__(self, provider="codex", model="test-model"):
        self.provider = provider
        self.model = model


class FakeAiSession:
    def __init__(self):
        self.name = "primary"
        self.primary = True
        self.model_client = FakeModelClient()
        self.history = ["one", "two"]


def _ai():
    return FakeAiSession()


def test_report_lists_files_and_aggregates_artifact_directories(tmp_path):
    (tmp_path / "prefix.log").write_text("hello")
    (tmp_path / "clive.log.1").write_text("old")
    (tmp_path / "conversation.2.jsonl").write_text("legacy")
    outputs = tmp_path / "command_outputs"
    outputs.mkdir()
    (outputs / "one.log").write_bytes(b"123")
    nested = outputs / "nested"
    nested.mkdir()
    (nested / "two.log").write_bytes(b"4567")
    registry = [
        {
            "name": "primary",
            "provider": "codex",
            "model": "test-model",
            "file": "conversation.jsonl",
            "primary": True,
        }
    ]
    (tmp_path / "ais.json").write_text(json.dumps(registry))
    history = CompactionHistory(tmp_path)
    history.record(
        "primary",
        "manual",
        {
            "before_items": 8,
            "after_items": 3,
            "before_tokens": 100,
            "after_tokens": 40,
        },
    )

    report = SessionInfo(tmp_path, [_ai()], Usage()).report()

    artifacts = next(
        item
        for item in report["directories"]
        if item["name"] == "command_outputs"
    )
    assert artifacts["files"] == 2
    assert artifacts["directories"] == 1
    assert artifacts["bytes"] == 7
    assert "one.log" not in json.dumps(report)
    assert {item["name"] for item in report["logs"]} == {
        "clive.log.1",
        "prefix.log",
    }
    assert report["legacy_conversation_archives"] == {
        "count": 1,
        "bytes": 6,
        "files": ["conversation.2.jsonl"],
    }
    assert report["compactions"]["history"][0]["trigger"] == "manual"
    assert report["active_ais"][0]["conversation_items"] == 2
    assert report["usage"]["total"]["input_tokens"] == 12
    assert report["warnings"] == []


def test_report_warns_about_invalid_registry_and_compaction_rows(tmp_path):
    (tmp_path / "ais.json").write_text("{}")
    (tmp_path / "compactions.jsonl").write_text("not-json\n[]\n")

    report = SessionInfo(tmp_path, [_ai()], Usage()).report()

    assert report["ais"] == []
    assert report["compactions"]["count"] == 0
    assert len(report["warnings"]) == 3


def test_ai_tool_accepts_standard_key_and_returns_the_report(tmp_path):
    tool = SessionInfoTool(SessionInfo(tmp_path, [_ai()], Usage()))

    result = run_tool(
        ToolCatalog([tool]),
        tool.name,
        {"key": "inspect-session", "expect": {"expected_bytes": 1000}},
    )

    report = json.loads(result.text)
    assert report["session"]["directory"] == str(tmp_path)
    assert not result.failed


def test_terminal_presentation_summarizes_session_without_dumping_json(
    tmp_path,
):
    (tmp_path / "prefix.log").write_text("hello")
    (tmp_path / "ais.json").write_text(
        json.dumps([
            {
                "name": "primary",
                "provider": "codex",
                "model": "test-model",
                "icon": "data:image/png;base64,private-encoded-icon",
            }
        ])
    )
    (tmp_path / "compactions.jsonl").write_text(
        json.dumps({
            "ai": "primary",
            "trigger": "manual",
            "error": (
                'request failed {"icon":"data:image/png;base64,'
                'private-encoded-error"}'
            ),
        })
        + "\nnot-json\n"
    )
    tool = SessionInfoTool(SessionInfo(tmp_path, [_ai()], Usage()))
    report = tool.execute(Cancellation())
    report_text = report.text

    output = tool.present({}, report).payload

    assert str(tmp_path) in output
    assert "prefix.log" in output
    assert "primary" in output
    assert "codex" in output
    assert "test-model" in output
    assert "input 12" in output
    assert "cached 4" in output
    assert "Compactions: 1" in output
    assert "request failed" in output
    assert "cannot read compactions.jsonl:2" in output
    assert '"session":' not in output
    assert "private-encoded-icon" not in output
    assert "private-encoded-error" not in output
    assert "private-encoded-icon" in report_text


def test_terminal_presentation_hides_structured_and_encoded_fields(tmp_path):
    session = tmp_path / 'session-{"secret":"private-path"}'
    session.mkdir()
    (session / "prefix.log").write_text("ordinary file")
    (session / "module[1].py").write_text("ordinary filename")
    (session / 'file-{"secret":"private-file"}').write_text("other file")
    (session / "ais.json").write_text(
        json.dumps([
            {
                "name": '{"secret":"private-agent"}',
                "model": "data:image/png;base64,private-registered-model",
            }
        ])
    )
    agent = _ai()
    agent.model_client.model = "data:image/png;base64,private-active-model"
    tool = SessionInfoTool(SessionInfo(session, [agent], Usage()))

    report = tool.execute(Cancellation())
    report_text = report.text
    output = tool.present({}, report).payload

    assert str(tmp_path) in output
    assert "prefix.log" in output
    assert "module[1].py" in output
    assert "primary" in output
    assert "codex" in output
    assert "input 12" in output
    for value in (
        "private-path",
        "private-file",
        "private-agent",
        "private-registered-model",
        "private-active-model",
    ):
        assert value not in output
        assert value in report_text


def test_terminal_presentation_does_not_extract_structured_agent_metadata(
    tmp_path,
):
    (tmp_path / "ais.json").write_text(
        json.dumps([
            {"name": json.dumps({"message": "private-agent-metadata"})}
        ])
    )
    tool = SessionInfoTool(SessionInfo(tmp_path, [_ai()], Usage()))

    report = tool.execute(Cancellation())
    report_text = report.text
    output = tool.present({}, report).payload

    assert "primary" in output
    assert "private-agent-metadata" not in output
    assert "private-agent-metadata" in report_text


def test_terminal_presentation_handles_deep_structured_agent_metadata(tmp_path):
    deeply_nested = "[" * 1500 + "]" * 1500
    (tmp_path / "ais.json").write_text(json.dumps([{"name": deeply_nested}]))
    tool = SessionInfoTool(SessionInfo(tmp_path, [_ai()], Usage()))

    report = tool.execute(Cancellation())
    output = tool.present({}, report).payload

    assert "primary" in output
    assert deeply_nested not in output


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (
            ToolResult.error("session information failed"),
            "session information failed",
        ),
        (ToolResult('{"secret":'), "invalid session information"),
        (
            ToolResult.from_details({"unknown": "private-metadata"}),
            "invalid session information",
        ),
        (
            ToolResult.error('request failed {"secret":"private-metadata"}'),
            "request failed",
        ),
    ],
)
def test_terminal_presentation_reports_errors_without_raw_payloads(
    tmp_path, output, expected
):
    tool = SessionInfoTool(SessionInfo(tmp_path, [_ai()], Usage()))

    presentation = tool.present({"key": "info"}, output)

    assert presentation.kind == "error"
    assert expected in presentation.payload
    assert "private-metadata" not in presentation.payload
    assert '"secret"' not in presentation.payload


def test_terminal_presentation_does_not_expose_structured_error_key(tmp_path):
    tool = SessionInfoTool(SessionInfo(tmp_path, [_ai()], Usage()))
    presentation = tool.present(
        {"key": '{"secret":"private-key"}'}, ToolResult("invalid result")
    )

    assert presentation.kind == "error"
    assert "invalid session information" in presentation.payload
    assert "private-key" not in presentation.render()


def test_compaction_history_records_errors(tmp_path):
    history = CompactionHistory(tmp_path)

    history.record("reviewer", "automatic", {"error": "cancelled"})

    event = json.loads((tmp_path / "compactions.jsonl").read_text())
    assert event["ai"] == "reviewer"
    assert event["trigger"] == "automatic"
    assert event["error"] == "cancelled"
    assert event["timestamp"].endswith("+00:00")
