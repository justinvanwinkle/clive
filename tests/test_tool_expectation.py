import json
import time

import pytest

from clive import tool_expectation
from clive.tool_expectation import evaluate_result
from clive.tool_expectation import run_expectation_schema
from clive.tool_expectation import ToolDeadline
from clive.tool_expectation import valid_expectation
from clive.tools.result import ToolResult
from clive.worker_thread import Shutdown


@pytest.mark.parametrize(
    ("expected", "actual", "rejected"),
    [(10, 100, True), (100, 1000, True), (1000, 2000, False)],
)
def test_line_heuristic_examples(tmp_path, expected, actual, rejected):
    output = ToolResult("x\n" * actual)

    result = evaluate_result(
        {"expected_lines": expected},
        output,
        tmp_path,
        elapsed_seconds=0.1,
        deadline_expired=False,
    )

    assert ("rejected_tool_result" in result.text) is rejected
    assert result.failed is rejected


def test_rejection_writes_stats_and_output_file(tmp_path):
    output = "x" * 10000

    result = json.loads(
        evaluate_result(
            {"expected_bytes": 1000},
            ToolResult(output),
            tmp_path,
            elapsed_seconds=1.25,
            deadline_expired=False,
        ).text
    )["rejected_tool_result"]

    assert result["exceeded"] == ["expected_bytes"]
    assert result["actual"] == {"lines": 1, "bytes": 10000, "time": 1.25}
    artifact = tmp_path / result["output_file"]
    assert artifact.read_text() == output


def test_byte_allowance_accepts_equality(tmp_path):
    output = ToolResult("x" * 9192)

    assert (
        evaluate_result(
            {"expected_bytes": 1000},
            output,
            tmp_path,
            elapsed_seconds=0.1,
            deadline_expired=False,
        )
        == output
    )


def test_rejection_reuses_complete_tool_artifact(tmp_path):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    artifact = directory / "ABC_output.log"
    artifact.write_text("line\n" * 100)
    details = {"output_path": str(artifact), "output": "short"}
    returned = ToolResult(
        json.dumps(details), artifact_path=str(artifact), details=details
    )

    result = json.loads(
        evaluate_result(
            {"expected_lines": 10},
            returned,
            tmp_path,
            elapsed_seconds=0.2,
            deadline_expired=False,
        ).text
    )["rejected_tool_result"]

    assert result["actual"]["lines"] == 100
    assert result["output_file"] == "command_outputs/ABC_output.log"


def test_accepted_command_result_includes_artifact_output(tmp_path):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    artifact = directory / "ABC_output.log"
    artifact.write_text("command works\n")
    details = {"status": "ok", "output_path": str(artifact)}
    returned = ToolResult(
        json.dumps(details), artifact_path=str(artifact), details=details
    )

    result = json.loads(
        evaluate_result(
            {"expected_lines": 10},
            returned,
            tmp_path,
            elapsed_seconds=0.2,
            deadline_expired=False,
        ).text
    )

    assert result["output"] == "command works\n"
    assert artifact.read_text() == "command works\n"


def test_time_deadline_forces_rejection(tmp_path):
    result = json.loads(
        evaluate_result(
            {"expected_time": 1},
            ToolResult("done"),
            tmp_path,
            elapsed_seconds=1,
            deadline_expired=True,
        ).text
    )["rejected_tool_result"]

    assert result["exceeded"] == ["expected_time"]


def test_rejected_read_preserves_failure_detail_but_not_baseline(tmp_path):
    output = ToolResult(
        "partial output",
        failed=True,
        failure_summary="second read failed",
        read_baselines=({"path": "/workspace/source.py"},),
    )

    result = evaluate_result(
        {"expected_time": 1},
        output,
        tmp_path,
        elapsed_seconds=1,
        deadline_expired=True,
    )

    assert result.failed
    assert result.failure_summary == "second read failed"
    assert result.read_baselines == ()
    rejection = json.loads(result.text)["rejected_tool_result"]
    artifact = tmp_path / rejection["output_file"]
    assert artifact.read_text() == "partial output"


@pytest.mark.parametrize(("elapsed", "rejected"), [(16, False), (16.001, True)])
def test_low_time_expectation_allows_fifteen_extra_seconds(
    tmp_path, elapsed, rejected
):
    result = evaluate_result(
        {"expected_time": 1},
        ToolResult("done"),
        tmp_path,
        elapsed_seconds=elapsed,
        deadline_expired=False,
    )

    assert ("rejected_tool_result" in result.text) is rejected
    assert result.failed is rejected


def test_deadline_cancels_at_allowed_time(monkeypatch):
    class Cancellation:
        cancelled = False

        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(tool_expectation, "EXPECTATION_TIME_TOLERANCE", 0.01)
    cancellation = Cancellation()

    shutdown = Shutdown()
    with ToolDeadline({"expected_time": 0}, cancellation, shutdown) as deadline:
        time.sleep(0.03)

    assert deadline.expired
    assert cancellation.cancelled
    shutdown.close()


def test_closed_deadline_cannot_cancel_later(monkeypatch):
    class Cancellation:
        cancelled = False

        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(tool_expectation, "EXPECTATION_TIME_TOLERANCE", 0.02)
    cancellation = Cancellation()

    shutdown = Shutdown()
    with ToolDeadline({"expected_time": 0}, cancellation, shutdown):
        pass
    time.sleep(0.04)

    assert not cancellation.cancelled
    shutdown.close()


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"unknown": 1},
        {"expected_lines": 1.5},
        {"expected_bytes": -1},
        {"expected_time": True},
    ],
)
def test_invalid_expectations_are_rejected(value):
    assert not valid_expectation(value)


def test_expectation_accepts_all_supported_keys():
    value = {"expected_lines": 1, "expected_bytes": 2, "expected_time": 3.5}

    assert valid_expectation(value)


@pytest.mark.parametrize("field", ["expected_lines", "expected_bytes"])
def test_expectation_accepts_large_integer_limits(field):
    value = {field: 10**400}

    assert valid_expectation(value)


def test_run_expectation_requires_byte_and_time_failure_limits():
    schema = run_expectation_schema()

    assert schema["required"] == ["expected_bytes", "expected_time"]
    assert "not estimates" in schema["description"]
