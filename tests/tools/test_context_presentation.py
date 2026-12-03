import base64
import io
import json
from pathlib import Path

import pytest

from clive.constants import FILTER_RESULT_PRODUCER
from clive.editing.undo import UndoManager
from clive.output_artifacts import write_output
from clive.session.rendering import display_xml
from clive.session.rendering import replay_transcript
from clive.session.rendering import tool_presentation_journal_message
from clive.session.rendering import tool_result_display
from clive.tools.mcp_service import McpCallTool
from clive.tools.mcp_service import McpHelpTool
from clive.tools.result import ToolResult
from clive.tools.server import JsonQueryTool
from clive.tools.server import RipgrepTool
from clive.tools.server import ToolClient
from clive.tools.tool import prepare_tool_result
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool


@pytest.fixture
def client(tmp_path):
    session = tmp_path / "session"
    return ToolClient(
        make_builtin_server(tmp_path, UndoManager(session / "undo"), session)
    )


def fs_result(client, operations):
    arguments = {"ops": operations, "expect": {"expected_bytes": 10000}}
    output = run_tool(client, "fs", arguments)
    return client.find_tool("fs"), arguments, output


def structured_result(details, *, failed=False, producer=None):
    return ToolResult(
        json.dumps(details), failed=failed, details=details, producer=producer
    )


def test_read_summary_preserves_full_model_context(client, tmp_path):
    (tmp_path / "source.py").write_text("unique_source_body\n" * 12)
    tool, arguments, output = fs_result(
        client, [{"key": "inspect", "op": "read", "path": "source.py"}]
    )

    compact, model = prepare_tool_result(tool, arguments, output, compact=True)

    assert "Read source.py (whole file)" in compact.payload
    assert "unique_source_body" not in compact.payload
    assert "Full context: prefix.log" in compact.payload
    assert "unique_source_body" in model
    assert "unique_source_body" in tool.present(arguments, output).payload


@pytest.mark.parametrize(
    "prefix",
    ["data:image/png;base64,", "DATA:image/png;BASE64,", "data:text/plain,"],
)
def test_patch_summary_hides_encoded_payload_but_keeps_model_diff(
    client, tmp_path, prefix
):
    (tmp_path / "edit.txt").write_text("before\n")
    payload = prefix + "a" * 200
    document = (
        "*** Begin Patch\n*** Update File: edit.txt\n@@\n"
        f"-before\n+{payload}\n*** End Patch"
    )
    tool, arguments, output = fs_result(
        client, [{"key": "edit", "op": "patch", "document": document}]
    )

    compact, model = prepare_tool_result(tool, arguments, output, compact=True)

    assert payload not in compact.render()
    assert payload in model
    assert (tmp_path / "edit.txt").read_text() == payload + "\n"


def test_binary_read_hides_structured_filename_in_compact_display(
    client, tmp_path
):
    path = '{"secret":"private-name"}.bin'
    (tmp_path / path).write_bytes(b"\xff\x00")
    tool, arguments, output = fs_result(
        client, [{"key": "inspect", "op": "read", "path": path}]
    )

    compact, model = prepare_tool_result(tool, arguments, output, compact=True)

    assert "private-name" not in compact.render()
    assert "private-name" in model
    assert "binary" in model.lower()


def test_read_selection_summary_uses_actual_files_and_ranges(client, tmp_path):
    (tmp_path / "one.py").write_text("first\nselected\nlast\n")
    (tmp_path / "two.py").write_text("first\nselected\n")
    tool, arguments, output = fs_result(
        client,
        [
            {
                "key": "inspect",
                "op": "read",
                "path": "*.py",
                "start_line": 2,
                "end_line": 3,
            }
        ],
    )

    compact = tool.present_compact(arguments, output).payload

    assert "Read one.py:2-3" in compact
    assert "Read two.py:2-2" in compact
    assert "selected" not in compact


def test_read_batch_summary_is_bounded_with_omitted_count(client, tmp_path):
    operations = []
    for index in range(5):
        path = f"source{index}.py"
        (tmp_path / path).write_text("body\n")
        operations.append({
            "key": f"inspect{index}",
            "op": "read",
            "path": path,
        })
    tool, arguments, output = fs_result(client, operations)

    compact = tool.present_compact(arguments, output).payload

    assert compact.count("Read source") == 3
    assert "+2 context rows omitted" in compact
    assert "source4.py" in tool.model_output(arguments, output)
    terminal = io.StringIO()
    display_xml(compact, color=False, pygments_style=None, output=terminal)
    lines = terminal.getvalue().splitlines()
    assert len([line for line in lines if line.startswith("Read ")]) == 3


def test_mixed_batch_keeps_complete_diff_and_hides_read_body(client, tmp_path):
    (tmp_path / "source.txt").write_text("read_body\n")
    (tmp_path / "edit.txt").write_text("context\nbefore\ntail\n")
    document = (
        "*** Begin Patch\n*** Update File: edit.txt\n@@\n"
        " context\n-before\n+after\n tail\n*** End Patch"
    )
    tool, arguments, output = fs_result(
        client,
        [
            {"key": "inspect", "op": "read", "path": "source.txt"},
            {"key": "edit", "op": "patch", "document": document},
        ],
    )

    compact = tool.present_compact(arguments, output).payload

    assert "Read source.txt" in compact
    assert "read_body" not in compact
    assert " context" in compact
    assert "-before" in compact
    assert "+after" in compact
    assert " tail" in compact


def test_failed_batch_keeps_successful_context_and_failure(client, tmp_path):
    (tmp_path / "source.txt").write_text("successful_body\n")
    tool, arguments, output = fs_result(
        client,
        [
            {"key": "inspect", "op": "read", "path": "source.txt"},
            {"key": "missing", "op": "read", "path": "missing.txt"},
        ],
    )

    compact = tool.present_compact(arguments, output).payload

    assert "Read source.txt" in compact
    assert "successful_body" not in compact
    assert "missing.txt" in compact
    assert "missing" in compact


def test_failed_batch_does_not_dump_a_successful_json_read(client, tmp_path):
    (tmp_path / "source.json").write_text('{"secret":"private-body"}\n')
    tool, arguments, output = fs_result(
        client,
        [
            {"key": "inspect", "op": "read", "path": "source.json"},
            {"key": "missing", "op": "read", "path": "missing.txt"},
        ],
    )

    compact, model = prepare_tool_result(tool, arguments, output, compact=True)

    assert "Read source.json" in compact.render()
    assert "missing.txt" in compact.render()
    assert "private-body" not in compact.render()
    assert "private-body" in model


def test_failed_fs_operation_hides_structured_key_and_reason(client):
    key = '{"secret":"private-key"}'
    operation = '{"secret":"private-operation"}'
    tool, arguments, output = fs_result(client, [{"key": key, "op": operation}])

    compact, model = prepare_tool_result(tool, arguments, output, compact=True)

    assert "unknown op" in compact.render()
    assert "private-key" not in compact.render()
    assert "private-operation" not in compact.render()
    assert "private-operation" in model


def test_truncated_listing_remains_visible_after_summary_budget(
    client, tmp_path
):
    operations = []
    for index in range(3):
        path = f"source{index}.py"
        (tmp_path / path).write_text("body\n")
        operations.append({"key": f"read{index}", "op": "read", "path": path})
    operations.append({
        "key": "list",
        "op": "glob",
        "pattern": "*.py",
        "max_results": 1,
    })
    tool, arguments, output = fs_result(client, operations)

    compact = tool.present_compact(arguments, output).payload

    assert "truncated listings" in compact
    assert "context rows omitted" in compact


def test_detail_path_does_not_replace_matching_edit_content(client, tmp_path):
    (tmp_path / "source.txt").write_text("body\n")
    document = (
        "*** Begin Patch\n*** Add File: edit.txt\n"
        "+Full context: prefix.log\n*** End Patch"
    )
    tool, arguments, output = fs_result(
        client,
        [
            {"key": "read", "op": "read", "path": "source.txt"},
            {"key": "edit", "op": "patch", "document": document},
        ],
    )

    compact, _model = prepare_tool_result(
        tool, arguments, output, compact=True, detail_path="/session/prefix.log"
    )

    assert "+Full context: prefix.log" in compact.payload
    assert "Full context: /session/prefix.log" in compact.payload


def test_raw_read_compact_presentation_retains_raw_bytes(client, tmp_path):
    directory = tmp_path / "session" / "command_outputs"
    directory.mkdir(parents=True)
    raw = b"\x1b[31mred\xff\x1b[0m\n"
    write_output(directory / "output.log", raw, kind="terminal")
    tool, arguments, output = fs_result(
        client,
        [
            {
                "key": "inspect",
                "op": "read",
                "path": "command_outputs/output.log",
            }
        ],
    )

    compact = tool.present_compact(arguments, output).payload
    assert "<command-output " in compact
    assert output.details is not None
    path = output.details["fs_display"][0]["raw_output_paths"][0]
    assert Path(path).read_bytes() == raw
    assert "red" not in compact


@pytest.mark.parametrize("count", [0, 1, 5])
def test_search_summary_shows_query_scope_count_without_matches(count):
    arguments = {"pattern": "needle", "paths": ["src"]}
    output = structured_result({
        "status": "ok",
        "matches": [
            {
                "path": "src/main.py",
                "line": index + 1,
                "column": 1,
                "text": "unique_match_body",
            }
            for index in range(count)
        ],
    })
    tool = RipgrepTool(None)

    compact, model = prepare_tool_result(tool, arguments, output, compact=True)

    assert "needle" in compact.payload
    assert "src" in compact.payload
    assert f"{count} match" in compact.payload
    assert "unique_match_body" not in compact.payload
    assert "Full context: prefix.log" in compact.payload
    if count:
        assert "unique_match_body" in model


def test_truncated_search_summary_distinguishes_partial_count():
    output = structured_result({
        "status": "ok",
        "truncated": True,
        "matches": [],
    })

    compact = RipgrepTool(None).present_compact({"pattern": "needle"}, output)

    assert "truncated" in compact.payload


def test_failed_search_keeps_partial_matches_and_reason():
    output = structured_result(
        {
            "status": "failed",
            "exit_code": 2,
            "stderr": "unreadable source",
            "matches": [
                {
                    "path": "src/main.py",
                    "line": 3,
                    "column": 1,
                    "text": "partial_match",
                }
            ],
        },
        failed=True,
    )

    compact = RipgrepTool(None).present_compact({"key": "search"}, output)

    assert "partial_match" in compact.payload
    assert "unreadable source" in compact.payload


def test_search_summary_hides_structured_pattern_and_partial_matches():
    pattern = '{"secret":"private-pattern"}'
    output = structured_result(
        {
            "status": "failed",
            "stderr": "unreadable source",
            "matches": [
                {
                    "path": "src/config.json",
                    "line": 3,
                    "column": 1,
                    "text": '{"secret":"private-match"}',
                }
            ],
        },
        failed=True,
    )

    compact = RipgrepTool(None).present_compact({"pattern": pattern}, output)

    assert "unreadable source" in compact.render()
    assert "src/config.json" in compact.render()
    assert "private-pattern" not in compact.render()
    assert "private-match" not in compact.render()


def test_successful_search_summary_does_not_echo_structured_pattern():
    arguments = {"pattern": '{"secret":"private-pattern"}'}
    output = structured_result({"status": "ok", "matches": []})

    compact = RipgrepTool(None).present_compact(arguments, output)

    assert "Searched" in compact.render()
    assert "0 matches" in compact.render()
    assert "private-pattern" not in compact.render()


def test_failed_json_query_shows_error_and_output_reference():
    output = structured_result(
        {
            "status": "failed",
            "exit_code": 2,
            "output_path": "command_outputs/query-error.log",
        },
        failed=True,
    )
    compact, model = prepare_tool_result(
        JsonQueryTool(None), {"key": "query"}, output, compact=True
    )

    assert "exit code 2" in compact.render()
    assert "command_outputs/query-error.log" in compact.render()
    assert "<command-output" not in compact.render()
    assert model == output.text


def test_filtered_structured_result_shows_artifact_reference():
    output = structured_result(
        {
            "status": "ok",
            "result_producer": "filter",
            "output_path": "command_outputs/filtered.log",
        },
        producer=FILTER_RESULT_PRODUCER,
    )
    tool = RipgrepTool(None)

    compact, model = prepare_tool_result(
        tool, {"ripgrep_filter": "needle"}, output, compact=True
    )

    assert "command_outputs/filtered.log" in compact.render()
    assert "<command-output" not in compact.render()
    assert model == output.text


def test_mcp_help_summary_keeps_schemas_for_model_and_audit():
    output = structured_result({
        "results": [
            {
                "server": "github",
                "tool": "get_pull_request_files",
                "revision": "current",
                "definition": {"description": "unique_schema_body" * 100},
            }
        ]
    })
    tool = McpHelpTool(None, "")

    compact, model = prepare_tool_result(
        tool, {}, output, compact=True, detail_path="/session/prefix.log"
    )

    assert "github/get_pull_request_files" in compact.payload
    assert "unique_schema_body" not in compact.payload
    assert "Full context: /session/prefix.log" in compact.payload
    assert model == output.text
    assert "unique_schema_body" in tool.present({}, output).payload


@pytest.mark.parametrize(
    ("output", "details"),
    [
        (json.dumps([{"patch": "unique_remote_body" * 100}]), None),
        ("unique_remote_body\n" * 100, None),
        (None, {"status": "ok", "message": "unique_remote_body" * 100}),
    ],
    ids=["json-array", "plain-text", "json-object"],
)
def test_mcp_call_summary_keeps_full_remote_result(output, details):
    tool = McpCallTool(None)
    arguments = {"server": "github", "tool": "get_pull_request_files"}

    result = (
        ToolResult(output)
        if details is None
        else ToolResult.from_details(details)
    )
    compact, model = prepare_tool_result(tool, arguments, result, compact=True)

    assert "github/get_pull_request_files" in compact.payload
    assert "unique_remote_body" not in compact.payload
    assert "Full context: prefix.log" in compact.payload
    assert model == (output if details is None else json.dumps(details))
    assert "unique_remote_body" in tool.present(arguments, result).payload


def test_mcp_help_summary_keeps_failures_without_successful_schema_dump():
    output = structured_result({
        "results": [
            {
                "server": "github",
                "tool": "read",
                "definition": {"description": "unique_schema_body"},
                "stale": True,
                "error": "refresh failed",
            },
            {"server": "other", "tool": "read", "error": "unavailable"},
        ]
    })

    compact = McpHelpTool(None, "").present_compact({}, output)

    assert "refresh failed" in compact.payload
    assert "stale" in compact.payload
    assert "unavailable" in compact.payload
    assert "unique_schema_body" not in compact.payload


def test_mcp_call_compact_keeps_explicit_remote_failure_summary():
    result = ToolResult(
        "remote tool failed", failed=True, failure_summary="permission denied"
    )
    compact = McpCallTool(None).present_compact({}, result)

    assert "permission denied" in compact.payload


@pytest.mark.parametrize("opener", ["{", "["])
def test_mcp_error_hides_multiline_json_body(opener):
    body = f'HTTP 500: server rejected payload = {opener}\n  "private-body"\n]'
    output = ToolResult.error(body)
    tool = McpCallTool(None)

    compact, model = prepare_tool_result(tool, {}, output, compact=True)

    assert "HTTP 500" in compact.render()
    assert "private-body" not in compact.render()
    assert model == output.text


def test_mcp_plain_failure_shows_actionable_reason():
    tool = McpCallTool(None)
    output = ToolResult("MCP tool error: permission denied", failed=True)

    compact, model = prepare_tool_result(tool, {}, output, compact=True)

    assert "permission denied" in compact.render()
    assert model == output.text


@pytest.mark.parametrize("byte_count", [30, 45])
@pytest.mark.parametrize("leading_slash", [False, True])
def test_mcp_error_hides_short_unpadded_encoded_payload(
    byte_count, leading_slash
):
    tool = McpCallTool(None)
    data = (b"\xff" * 3 if leading_slash else b"") + bytes(range(byte_count))
    payload = base64.b64encode(data).decode().rstrip("=")
    output = ToolResult.error(f"remote failure: {payload}")

    compact, model = prepare_tool_result(tool, {}, output, compact=True)

    assert "remote failure" in compact.render()
    assert payload not in compact.render()
    assert model == output.text


def test_mcp_help_summary_bounds_rows_and_prioritizes_failures():
    selections = [
        {"server": "github", "tool": "long_identifier" * 20} for _ in range(5)
    ]
    selections.append({
        "server": "other",
        "tool": "read",
        "error": "connection unavailable",
    })
    output = structured_result({"results": selections})

    compact = McpHelpTool(None, "").present_compact({}, output)

    rows = compact.payload.splitlines()
    assert "connection unavailable" in rows[0]
    assert len(rows) == 5
    assert all(len(row) <= 120 for row in rows[:3])
    assert "omitted" in rows[3]


def test_mcp_summary_keeps_full_audit_without_replay_dump(tmp_path):
    tool = McpCallTool(None)
    arguments = {"server": "github", "tool": "get_pull_request_files"}
    result = ToolResult(json.dumps([{"patch": "unique_remote_body\n" * 100}]))
    visible = tool_result_display(tool, arguments, result)
    complete = tool.present(arguments, result).render()
    journal = tool_presentation_journal_message(complete, visible)
    transcript = tmp_path / "prefix.log"
    transcript.write_text(journal)
    live = io.StringIO()
    display_xml(visible, color=False, pygments_style=None, output=live)
    replay = io.StringIO()

    replay_transcript(
        transcript, color=False, pygments_style=None, stream=replay
    )

    assert "unique_remote_body" in journal
    assert "unique_remote_body" not in live.getvalue()
    assert "github/get_pull_request_files" in live.getvalue()
    assert replay.getvalue() == live.getvalue()


def test_filtered_mcp_result_shows_artifact_reference():
    output = structured_result(
        {
            "status": "ok",
            "result_producer": "filter",
            "output_path": "command_outputs/filtered.log",
        },
        producer=FILTER_RESULT_PRODUCER,
    )

    compact, model = prepare_tool_result(
        McpCallTool(None), {"json_query_filter": "."}, output, compact=True
    )

    assert "command_outputs/filtered.log" in compact.render()
    assert "<command-output" not in compact.render()
    assert model == output.text
