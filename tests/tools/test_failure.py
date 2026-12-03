import json
import sys

import pytest

from clive.editing.undo import UndoManager
from clive.providers.http import Cancellation
from clive.tools.arguments import decode_tool_arguments
from clive.tools.arguments import split_tool_input
from clive.tools.failure import describe_failure
from clive.tools.server import ToolClient
from clive.worker_thread import Shutdown
from tests.tool_server import make_builtin_server
from tests.tool_server import work_for


def test_failure_reports_all_argument_problems_with_registered_schema():
    schema = {
        "type": "object",
        "properties": {
            "task": {"type": "string", "minLength": 1},
            "access": {"enum": ["read_only", "workspace"]},
            "ops": {
                "type": "array",
                "items": {"type": "integer", "minimum": 1},
            },
        },
        "required": ["task"],
        "additionalProperties": False,
    }
    definition = {"name": "example", "parameters": schema}
    arguments = {"context": "empty", "access": "bad", "ops": [0, True]}
    result = json.loads(
        describe_failure(definition, arguments, '{"error":"invalid arguments"}')
    )
    details = result["tool_error_details"]
    assert details["input_schema"] == schema
    assert details["tool"] == "example"
    problems = details["problems"]
    for path in ("$.task", "$.context", "$.access", "$.ops[0]", "$.ops[1]"):
        assert any(problem["path"] == path for problem in problems)
    assert result["error"] == "invalid arguments"


def test_failure_preserves_execution_outcome_without_inventing_input_errors():
    definition = {"name": "run", "parameters": {"type": "object"}}
    original = {"status": "failed", "exit_code": 7, "output_path": "out.log"}
    result = json.loads(describe_failure(definition, {}, json.dumps(original)))
    assert original.items() <= result.items()
    assert result["tool_error_details"]["problems"] == []
    assert "retry" in result["tool_error_details"]


def test_failure_invalid_json_identifies_location_and_returns_schema():
    definition = {"name": "example", "parameters": {"type": "object"}}
    with pytest.raises(ValueError) as invalid:
        decode_tool_arguments('{"a":')
    result = json.loads(
        describe_failure(
            definition, {}, "failed", argument_problem=str(invalid.value)
        )
    )
    details = result["tool_error_details"]
    assert details["problems"][0]["path"] == "$"
    assert "column" in details["problems"][0]["message"]
    assert result["result"] == "failed"


def test_failure_reports_excessive_schema_nesting_without_crashing():
    depth = sys.getrecursionlimit() + 10
    schema = {"type": "integer"}
    for _ in range(depth):
        schema = {"type": "array", "items": schema}
    definition = {"name": "example", "parameters": schema}
    arguments = 0
    for _ in range(depth):
        arguments = [arguments]

    result = json.loads(describe_failure(definition, arguments, "failed"))

    assert result["result"] == "failed"
    assert "recursion" in result["tool_error_details"]["problems"][0]["message"]


def test_failure_exclusive_alternatives_explain_conflict():
    definition = {
        "name": "copy",
        "parameters": {
            "type": "object",
            "oneOf": [{"required": ["text"]}, {"required": ["path"]}],
        },
    }
    result = json.loads(
        describe_failure(
            definition, {"text": "x", "path": "x"}, '{"error":"conflict"}'
        )
    )
    assert (
        "exactly one"
        in (result["tool_error_details"]["problems"][0]["message"])
    )


@pytest.mark.parametrize("rejected", [False, True])
def test_background_failure_keeps_schema_and_untouched_command_artifact(
    tmp_path, rejected
):
    client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )
    definition = next(
        item for item in client.responses_tools() if item["name"] == "run"
    )
    raw = b"\x1b[31mfailed\x1b[0m\n" + b"x" * 9500
    arguments = {
        "command": [
            sys.executable,
            "-c",
            f"import os; os.write(1, {raw!r}); raise SystemExit(7)",
        ],
        "key": "failed",
        "expect": {
            "expected_bytes": 0 if rejected else 20000,
            "expected_time": 5,
        },
    }
    with Shutdown() as shutdown:
        output, status, _elapsed = work_for(
            client.find_entry("run"),
            split_tool_input(tmp_path, **arguments),
            tmp_path,
            shutdown=shutdown,
            failure_arguments=arguments,
        ).run(Cancellation())
    result = json.loads(output.text)
    assert status == "error"
    assert (
        result["tool_error_details"]["input_schema"] == definition["parameters"]
    )
    if rejected:
        path = tmp_path / result["rejected_tool_result"]["output_file"]
    else:
        path = tmp_path / result["output_path"]
        assert result["exit_code"] == 7
    assert path.read_bytes() == raw


def test_queued_work_leaves_request_arguments_unchanged(tmp_path):
    client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )
    program = "print('original' * 1200); raise SystemExit(7)"
    arguments = {
        "command": [sys.executable, "-c", program],
        "key": "original",
        "expect": {"expected_bytes": 0, "expected_time": 5},
    }
    work = work_for(
        client.find_entry("run"),
        split_tool_input(tmp_path, **arguments),
        tmp_path,
        shutdown=Shutdown(),
        failure_arguments=arguments,
    )

    output, status, _elapsed = work.run(Cancellation())
    assert arguments == {
        "command": [sys.executable, "-c", program],
        "key": "original",
        "expect": {"expected_bytes": 0, "expected_time": 5},
    }
    assert status == "error"
    result = json.loads(output.text)
    assert result["tool_error_details"]["problems"] == []
    rejection = result["rejected_tool_result"]
    assert rejection["exceeded"] == ["expected_bytes"]
    assert (tmp_path / rejection["output_file"]).read_bytes() == (
        b"original" * 1200 + b"\n"
    )


def test_cancelled_filesystem_batch_consumes_no_operation_keys(tmp_path):
    client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )
    source = tmp_path / "source.txt"
    source.write_text("original\n")
    arguments = {
        "ops": [{"op": "read", "key": "read", "path": source.name}],
        "expect": {"expected_bytes": 10000},
    }
    entry = client.find_entry("fs")
    first = work_for(
        entry, split_tool_input(tmp_path, **arguments), tmp_path, shutdown=None
    )
    cancel = Cancellation()
    cancel.cancel()

    output, _status, _elapsed = first.run(cancel)
    assert output.failed
    assert output.details["results"] == []

    # The cancelled batch must not reserve the operation key.
    retry = work_for(
        entry, split_tool_input(tmp_path, **arguments), tmp_path, shutdown=None
    )
    output, _status, _elapsed = retry.run(Cancellation())
    assert not output.failed
    assert "original" in output.details["results"][0]["content"]
