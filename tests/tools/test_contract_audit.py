import json
import sys
from pathlib import Path

import pytest

from clive.editing.undo import UndoManager
from clive.modes.python import PythonMode
from clive.paths import managed_cache_root
from clive.providers.http import Cancellation
from clive.session.background import AckTool
from clive.session.background import BackgroundWork
from clive.session.background import KillTool
from clive.session.background import PsTool
from clive.tool_expectation import evaluate_result
from clive.tools.arguments import split_tool_input
from clive.tools.catalog import ToolCatalog
from clive.tools.json_query import JaqEnvironment
from clive.tools.json_query import JsonQueryExecutor
from clive.tools.mcp import CombinedToolClient
from clive.tools.mcp_service import McpCallTool
from clive.tools.result_filter import ToolResultFilter
from clive.tools.server import ToolClient
from clive.tools.tool import prepare_tool_result
from clive.worker_thread import Shutdown
from tests.mcp_support import mcp_arguments
from tests.mcp_support import ResponseService
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool
from tests.tool_server import work_for


@pytest.fixture
def client(tmp_path):
    return ToolClient(
        make_builtin_server(
            tmp_path,
            UndoManager(tmp_path / "session" / "undo"),
            tmp_path / "session",
            shell_timeout_seconds=5,
            max_shell_output_bytes=10,
            json_query_timeout_seconds=5,
            ripgrep_timeout_seconds=5,
            max_ripgrep_output_bytes=100000,
            max_read_bytes=100000,
        )
    )


def fs_call(client, *operations):
    return run_tool(
        client,
        "fs",
        {
            "key": "audit",
            "expect": {"expected_bytes": 100000},
            "ops": list(operations),
        },
    ).text


def test_invalid_fs_operation_does_not_discard_later_results(client, tmp_path):
    (tmp_path / "valid.txt").write_text("still readable\n")

    output = fs_call(
        client,
        {"key": "invalid", "op": "read", "path": 42},
        {"key": "valid", "op": "read", "path": "valid.txt"},
    )

    assert "error" in output
    assert "still readable" in output


def test_read_glob_does_not_recursively_expand_matching_directories(
    client, tmp_path
):
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "not-a-direct-match.txt").write_text("nested content\n")
    (tmp_path / "direct.txt").write_text("direct content\n")

    output = fs_call(client, {"key": "read", "op": "read", "path": "*"})

    assert "direct content" in output
    assert "nested content" not in output


def test_undo_handles_multiple_sections_for_one_file(client, tmp_path):
    path = tmp_path / "repeated.txt"
    path.write_text("first\n")
    document = (
        "*** Begin Patch\n*** Update File: repeated.txt\n@@\n-first\n+second\n"
        "*** Update File: repeated.txt\n@@\n-second\n+third\n*** End Patch"
    )
    fs_call(client, {"key": "edit", "op": "patch", "document": document})
    assert path.read_text() == "third\n"

    output = fs_call(client, {"key": "undo", "op": "undo", "of": "edit"})

    assert "reverted" in output
    assert path.read_text() == "first\n"


def test_run_respects_configured_model_output_limit(client, tmp_path):
    result = run_tool(
        client,
        "run",
        {
            "key": "output",
            "command": [sys.executable, "-c", "print('x' * 100)"],
            "expect": {"expected_bytes": 1000, "expected_time": 5},
        },
    )
    output = json.loads(
        evaluate_result(
            {"expected_bytes": 1000, "expected_time": 5},
            result,
            tmp_path / "session",
            elapsed_seconds=0,
            deadline_expired=False,
        ).text
    )

    assert Path(output["output_path"]).read_bytes() == b"x" * 100 + b"\n"
    assert "truncated" in output["output"]
    assert "x" * 11 not in output["output"]


def test_filter_does_not_turn_failed_command_into_success(client, tmp_path):
    result_filter = ToolResultFilter(
        tmp_path,
        tmp_path / "session",
        json_query_command=lambda: ["jaq"],
        json_query_timeout_seconds=5,
        max_json_query_output_bytes=100000,
        ripgrep_command=lambda: ["rg"],
        ripgrep_timeout_seconds=5,
        max_ripgrep_output_bytes=100000,
    )
    combined = CombinedToolClient(
        client, result_filter=result_filter, directory=client.directory
    )

    result = json.loads(
        run_tool(
            combined,
            "run",
            {
                "key": "failure",
                "command": [
                    sys.executable,
                    "-c",
                    "print('diagnostic'); raise SystemExit(7)",
                ],
                "ripgrep_filter": "diagnostic",
                "expect": {"expected_bytes": 100000, "expected_time": 5},
            },
        ).text
    )

    assert result["status"] == "failed"
    assert result["exit_code"] == 7


@pytest.mark.parametrize("exit_code", [0, 37])
def test_rejected_command_reports_execution_failure_to_model(
    client, tmp_path, exit_code
):
    arguments = {
        "key": "oversized",
        "command": [
            sys.executable,
            "-c",
            f"print('x' * 9000); raise SystemExit({exit_code})",
        ],
        "expect": {"expected_bytes": 32, "expected_time": 5},
    }
    session = tmp_path / "session"
    with Shutdown() as shutdown:
        result, status, _ = work_for(
            client.find_entry("run"),
            split_tool_input(client.directory, **arguments),
            session,
            shutdown=shutdown,
        ).run(Cancellation())

    _, model_output = prepare_tool_result(
        client.find_tool("run"), arguments, result, compact=True
    )
    rejection = json.loads(model_output)["rejected_tool_result"]
    assert rejection["exceeded"] == ["expected_bytes"]
    assert "x" * 100 not in model_output
    assert (session / rejection["output_file"]).read_bytes() == (
        b"x" * 9000 + b"\n"
    )
    assert status != "success"
    if exit_code:
        failure = rejection["execution_failure"]
        assert failure["exit_code"] == exit_code
        assert f"exit code {exit_code}" in failure["summary"]
    else:
        assert "execution_failure" not in rejection


@pytest.mark.parametrize(
    ("tool_type", "arguments", "expected"),
    [
        (PsTool, {}, {"jobs": []}),
        (KillTool, {"job": "missing"}, {"killed": [], "unknown": ["missing"]}),
        (
            AckTool,
            {"ids": ["missing"]},
            {"acknowledged": [], "unknown": ["missing"]},
        ),
    ],
)
def test_job_tools_accept_their_required_operation_key(
    tmp_path, tool_type, arguments, expected
):
    with Shutdown() as shutdown:
        background = BackgroundWork(
            tmp_path, shutdown, shutdown_timeout_seconds=1, max_jobs=1
        )
        tool = tool_type(background, "primary")
        assert "key" in tool.input_schema["required"]

        result = run_tool(
            ToolCatalog([tool]),
            tool.name,
            {"key": "audit", "expect": {"expected_bytes": 1000}, **arguments},
        )

    assert json.loads(result.text) == expected


class EchoConnection:
    def call(self, _name, arguments, cancel=None):
        return {"content": [{"type": "text", "text": json.dumps(arguments)}]}


def test_mcp_wrapper_preserves_remote_key_parameter():
    tool = McpCallTool(ResponseService(EchoConnection()))
    client = CombinedToolClient(ToolCatalog([tool]))

    result = run_tool(
        client,
        "mcp_call",
        mcp_arguments(
            "keyboard",
            "press",
            "revision",
            {"key": "Enter"},
            key="audit",
            expect={"expected_bytes": 1000},
        ),
    )

    assert json.loads(result.text) == {"key": "Enter"}


@pytest.mark.parametrize(
    ("source", "expression", "expected"),
    [
        ('{"items":[3,1,3]}', ".items | unique | sort", ["[1,3]"]),
        ('{"n":1}\n{"n":2}\n', ".n", ["1", "2"]),
        ("[]", ".[]", []),
    ],
)
def test_real_jaq_returns_expected_query_values(
    tmp_path, source, expression, expected
):
    (tmp_path / "input.json").write_text(source)
    environment = JaqEnvironment(
        managed_cache_root(),
        "3.1.1",
        install_timeout_seconds=30,
        lock_poll_seconds=0.01,
    )
    executor = JsonQueryExecutor(
        tmp_path, tmp_path / "session", environment.command, timeout_seconds=5
    )

    result = executor.execute(expression, "input.json", Cancellation())

    assert result["status"] == "ok"
    assert Path(result["output_path"]).read_text().splitlines() == expected


def test_real_python_diagnostics_clear_after_correction(tmp_path):
    path = tmp_path / "example.py"
    path.write_text('value: int = "wrong"\n')
    with Shutdown() as shutdown:
        with PythonMode(
            tmp_path,
            ["ty", "server"],
            shutdown=shutdown,
            reader_shutdown_timeout_seconds=1,
            request_timeout_seconds=10,
        ) as mode:
            broken = mode.diagnostics(path, cancel=Cancellation())
            assert any(item["code"] == "invalid-assignment" for item in broken)

            path.write_text("value: int = 1\n")
            corrected = mode.diagnostics(path, cancel=Cancellation())

    assert corrected == []
