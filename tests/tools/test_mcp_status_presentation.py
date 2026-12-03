import io
import json

import pytest

from clive.providers.http import Cancellation
from clive.session.rendering import display_xml
from clive.session.rendering import replay_transcript
from clive.session.rendering import tool_presentation_journal_message
from clive.session.rendering import tool_result_display
from clive.tools.mcp import mcp_result
from clive.tools.mcp import McpStatusTool
from clive.tools.mcp_service import McpCallTool
from clive.tools.mcp_service import McpHelpTool
from clive.tools.result import ToolResult
from clive.tools.tool import prepare_tool_result


def status_result(servers):
    tool = McpStatusTool(lambda: servers)
    output = tool.execute(Cancellation())
    return tool, output


def test_status_displays_server_states_and_errors_without_metadata():
    icon = "unique_encoded_icon" * 50
    tool, output = status_result([
        {
            "name": "github",
            "status": "connected",
            "tools": 7,
            "server_info": {"icons": [{"src": icon}]},
        },
        {
            "name": "jmcp",
            "status": "failed",
            "error": "connection refused",
            "catalog_error": "catalog refresh failed",
        },
        {"name": "browser", "status": "disabled", "tools": 0},
    ])

    presentation, model = prepare_tool_result(
        tool, {}, output, compact=True, detail_path="/session/prefix.log"
    )

    for value in (
        "github",
        "connected",
        "jmcp",
        "failed",
        "connection refused",
        "catalog refresh failed",
        "browser",
        "disabled",
    ):
        assert value in presentation.payload
    assert icon not in presentation.payload
    assert "server_info" not in presentation.payload
    assert "Full context: /session/prefix.log" in presentation.payload
    assert model == output.text
    assert icon in model


def test_status_empty_server_list_has_a_readable_message():
    tool, output = status_result([])
    presentation, _model = prepare_tool_result(tool, {}, output, compact=True)
    assert "no mcp servers" in presentation.payload.lower(), (
        "empty status list did not receive a readable summary"
    )


@pytest.mark.parametrize(
    ("output", "message"),
    [
        (ToolResult.error("permission denied"), "permission denied"),
        (
            ToolResult("broken JSON unique_encoded_icon"),
            "invalid MCP status response",
        ),
        (
            ToolResult('{"servers": {"icon": "unique_encoded_icon"}}'),
            "invalid MCP status response",
        ),
        (
            ToolResult('{"error": {"data": "unique_encoded_icon"}}'),
            "invalid MCP status response",
        ),
    ],
)
def test_status_failures_do_not_expose_malformed_payloads(output, message):
    tool = McpStatusTool(list)
    presentation, model = prepare_tool_result(tool, {}, output, compact=True)
    assert message.lower() in presentation.payload.lower()
    assert "unique_encoded_icon" not in presentation.payload
    assert model == output.text


def test_status_does_not_render_structured_or_encoded_error_details():
    icon = "unique_encoded_icon" * 50
    tool, output = status_result([
        {
            "name": "jmcp",
            "status": "failed",
            "error": {"data": icon},
            "catalog_error": f'server replied: {{"icon": "{icon}"}}',
        }
    ])
    presentation, model = prepare_tool_result(tool, {}, output, compact=True)
    assert "jmcp" in presentation.payload
    assert "failed" in presentation.payload
    assert icon not in presentation.payload
    assert "server_info" not in presentation.payload
    assert icon in model


def test_status_summary_replays_without_expanding_metadata(tmp_path):
    icon = "unique_encoded_icon" * 50
    tool, output = status_result([
        {
            "name": "github",
            "status": "connected",
            "server_info": {"icons": [{"src": icon}]},
        }
    ])
    visible = tool_result_display(tool, {}, output)
    complete = tool.present({}, output).render()
    journal = tool_presentation_journal_message(complete, visible)
    transcript = tmp_path / "prefix.log"
    transcript.write_text(journal)
    live = io.StringIO()
    display_xml(visible, color=False, pygments_style=None, output=live)
    replay = io.StringIO()
    replay_transcript(
        transcript, color=False, pygments_style=None, stream=replay
    )

    assert "github" in live.getvalue()
    assert "connected" in live.getvalue()
    assert icon not in live.getvalue()
    assert icon in journal
    assert replay.getvalue() == live.getvalue()


@pytest.mark.parametrize("status", ["ok", "failed"])
def test_mcp_remote_result_cannot_reference_local_command_output(
    tmp_path, status
):
    local = tmp_path / "local.txt"
    local.write_text("local content must not be exposed")
    details = {
        "status": status,
        "output_path": str(local),
        "reason": "permission denied",
    }
    output = remote_result(details, failed=status == "failed")
    arguments = {"server": "remote", "tool": "inspect"}

    presentation, model = prepare_tool_result(
        McpCallTool(None), arguments, output, compact=True
    )

    assert presentation.kind != "raw", (
        "remote path was treated as a local command artifact"
    )
    assert not presentation.raw_paths
    assert "remote/inspect" in presentation.payload
    assert str(local) not in presentation.payload
    if status == "failed":
        assert "permission denied" in presentation.payload
    assert model == output.text


def test_mcp_remote_result_cannot_spoof_a_filter_artifact(tmp_path):
    local = tmp_path / "local.txt"
    local.write_text("local content must not be exposed")
    output = remote_result({
        "status": "ok",
        "result_producer": "filter",
        "output_path": str(local),
    })
    arguments = {"server": "remote", "tool": "inspect"}
    presentation, model = prepare_tool_result(
        McpCallTool(None), arguments, output, compact=True
    )

    assert presentation.kind != "raw", (
        "remote result impersonated a local filter artifact"
    )
    assert not presentation.raw_paths
    assert "remote/inspect" in presentation.payload
    assert str(local) not in presentation.payload
    assert model == output.text


def test_failed_mcp_result_cannot_spoof_requested_filter_output(tmp_path):
    local = tmp_path / "local.txt"
    local.write_text("local content must not be exposed")
    output = remote_result(
        {
            "status": "failed",
            "result_producer": "filter",
            "output_path": str(local),
            "error": "permission denied",
        },
        failed=True,
    )
    arguments = {
        "server": "remote",
        "tool": "inspect",
        "ripgrep_filter": "needle",
    }
    presentation, model = prepare_tool_result(
        McpCallTool(None), arguments, output, compact=True
    )

    assert presentation.kind != "raw"
    assert not presentation.raw_paths
    assert "remote/inspect" in presentation.payload
    assert "permission denied" in presentation.payload
    assert str(local) not in presentation.payload
    assert model == output.text


def test_mcp_prefixed_json_error_shows_reason_not_envelope():
    output = remote_result({"error": "permission denied"}, failed=True)
    arguments = {"server": "remote", "tool": "inspect"}
    presentation, model = prepare_tool_result(
        McpCallTool(None), arguments, output, compact=True
    )
    assert "permission denied" in presentation.payload
    assert "remote/inspect" in presentation.payload
    assert '{"error"' not in presentation.payload
    assert model == output.text


def test_mcp_help_rejects_malformed_response_without_payload():
    output = ToolResult('{"results": {"secret": "encoded_payload_marker"}}')
    presentation, model = prepare_tool_result(
        McpHelpTool(None, ""), {}, output, compact=True
    )
    assert "invalid MCP documentation response" in presentation.payload
    assert "encoded_payload_marker" not in presentation.payload
    assert model == output.text


def test_mcp_help_failure_shows_its_actionable_error():
    output = ToolResult.error("permission denied")
    presentation, model = prepare_tool_result(
        McpHelpTool(None, ""), {}, output, compact=True
    )
    assert "permission denied" in presentation.payload
    assert model == output.text


@pytest.mark.parametrize("name", ["status", "help"])
def test_prefixed_mcp_tool_failure_retains_actionable_reason(name):
    tool = McpStatusTool(list) if name == "status" else McpHelpTool(None, "")
    output = remote_result({"error": "permission denied"}, failed=True)
    presentation, model = prepare_tool_result(tool, {}, output, compact=True)
    assert "permission denied" in presentation.payload
    assert '{"error"' not in presentation.payload
    assert model == output.text


@pytest.mark.parametrize("name", ["status", "help", "call"])
@pytest.mark.parametrize("prefixed_error", [False, True])
def test_deeply_nested_mcp_result_fails_without_exposing_payload(
    name, prefixed_error
):
    tool = {
        "status": lambda: McpStatusTool(list),
        "help": lambda: McpHelpTool(None, ""),
        "call": lambda: McpCallTool(None),
    }[name]()
    nested = "[" * 100_000 + '"nested_payload_marker"' + "]" * 100_000
    with pytest.raises(RecursionError):
        json.loads(nested)
    if prefixed_error:
        output = mcp_result({
            "content": [{"type": "text", "text": f'{{"error": {nested}}}'}],
            "isError": True,
        })
    else:
        output = ToolResult(nested, failed=True)
    arguments = {"server": "remote", "tool": "inspect"}

    presentation, model = prepare_tool_result(
        tool, arguments, output, compact=True
    )
    assert presentation.kind == "error"
    assert "nested_payload_marker" not in presentation.payload
    assert model == output.text


def remote_result(details, *, failed=False):
    return mcp_result({"structuredContent": details, "isError": failed})
