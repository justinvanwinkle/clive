import json
import threading

import pytest

from clive.editing.undo import UndoManager
from clive.output_artifacts import write_output
from clive.providers.http import Cancellation
from clive.session.background import BackgroundWork
from clive.session.rendering import display_xml
from clive.session.rendering import tool_result_display
from clive.session.subagents import SubagentTools
from clive.tool_expectation import evaluate_result
from clive.tools.arguments import split_tool_input
from clive.tools.mcp import CombinedToolClient
from clive.tools.result import ToolResult
from clive.tools.server import _fs_tool_result
from clive.tools.server import ToolClient
from clive.worker_thread import Shutdown
from tests.tool_server import execute_tool
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool
from tests.tool_server import work_for

ADD_FILE_PATCH = """\
*** Begin Patch
*** Add File: new.txt
+new
*** End Patch
"""


@pytest.mark.parametrize(
    ("status", "failed"),
    [
        ("ok", False),
        ("unchanged", False),
        ("changed", False),
        ("applied", False),
        ("reverted", False),
        ("error", True),
        ("failed", True),
        ("partial", True),
        ("malformed", True),
        ("conflict", True),
        ("missing", True),
        ("binary", True),
        ("too_large", True),
        ("unsupported", True),
        ("timeout", True),
        ("interrupted", True),
    ],
)
def test_fs_result_marks_operation_failure(status, failed):
    result = _fs_tool_result({
        "execution": "sequential",
        "results": [{"key": "op", "status": status}],
    })
    assert result.failed is failed


def test_empty_batch_success_and_diagnostic_failure():
    empty = {"execution": "sequential", "results": []}
    assert not _fs_tool_result(empty).failed
    assert _fs_tool_result(empty, interrupted=True).failed
    incomplete = {
        "execution": "sequential",
        "results": [{"status": "applied", "diagnostics_error": "offline"}],
    }
    assert _fs_tool_result(incomplete).failed


def test_invalid_glob_keeps_following_operation_in_batch(tmp_path):
    (tmp_path / "good.txt").write_text("ordinary text\n")
    client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )
    result = run_tool(
        client,
        "fs",
        {
            "ops": [
                {
                    "key": "invalid",
                    "op": "glob",
                    "pattern": "*",
                    "include": None,
                },
                {"key": "read", "op": "read", "path": "good.txt"},
            ]
        },
    )
    assert result.failed
    invalid, read = result.details["results"]
    assert invalid["status"] == "error"
    assert "include" in invalid["reason"]
    assert read["status"] == "ok"
    assert "ordinary text" in read["content"]


def test_read_only_rejects_mixed_batch_before_consuming_keys(tmp_path):
    (tmp_path / "source.txt").write_text("existing text\n")
    client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )
    child = SubagentTools(client, "read_only")
    read = {"key": "read", "op": "read", "path": "source.txt"}
    patch = {"key": "write", "op": "patch", "document": ADD_FILE_PATCH}

    denied = run_tool(child, "fs", {"ops": [read, patch]})
    assert denied.failed
    assert "read_only access" in denied.text
    assert not (tmp_path / "new.txt").exists()

    allowed = run_tool(child, "fs", {"ops": [read]})
    assert not allowed.failed
    assert "existing text" in allowed.details["results"][0]["content"]


class RejectUnexpectedFilter:
    def apply(self, *_arguments):
        pytest.fail("a failed batch must not reach the result filter")


class SelectResult:
    def apply(self, output, _name, _text, _cancel, *, cwd=None):
        assert output.text.startswith("# fs\n")
        return ToolResult("selected result")


@pytest.mark.parametrize(
    "ops", [[], [{"key": "read", "op": "read", "path": "good.txt"}]]
)
def test_successful_fs_batch_still_runs_filter(tmp_path, ops):
    (tmp_path / "good.txt").write_text("ordinary text\n")
    client = CombinedToolClient(
        ToolClient(
            make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
        ),
        result_filter=SelectResult(),
        directory=tmp_path,
    )
    output = run_tool(
        client,
        "fs",
        {
            "ops": ops,
            "expect": {"expected_bytes": 10000},
            "ripgrep_filter": "ordinary",
        },
    )
    assert output.text == "selected result"


def make_client(tmp_path):
    return CombinedToolClient(
        ToolClient(
            make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
        ),
        result_filter=RejectUnexpectedFilter(),
        directory=tmp_path,
    )


def test_fs_validation_error_is_readable_without_json(tmp_path):
    tool = make_client(tmp_path).find_tool("fs")
    output = execute_tool(tool, {})

    fragment = tool_result_display(tool, {}, output)

    assert "arguments.ops must be an array" in fragment
    assert '"error"' not in fragment


def test_malformed_fs_result_does_not_dump_structured_suffix(tmp_path):
    tool = make_client(tmp_path).find_tool("fs")
    output = ToolResult(
        'failure body follows\n{"metadata":"private-payload"}', failed=True
    )

    compact = tool.present_compact({"key": "inspect"}, output)

    assert "failure body follows" in compact.render()
    assert "private-payload" not in compact.render()


def failed_batch():
    return {
        "ripgrep_filter": "hide the error",
        "ops": [
            {"key": "bad", "op": "unknown"},
            {"key": "good", "op": "read", "path": "good.txt"},
        ],
    }


def test_mixed_fs_failure_survives_filter_and_expectation(tmp_path):
    (tmp_path / "good.txt").write_text("still readable\n")
    client = make_client(tmp_path)
    arguments = failed_batch()
    with Shutdown() as shutdown:
        output, status, _elapsed = work_for(
            client.find_entry("fs"),
            split_tool_input(
                tmp_path,
                key="batch",
                expect={"expected_bytes": 10000},
                **arguments,
            ),
            tmp_path,
            shutdown=shutdown,
        ).run(Cancellation())
    assert status == "error"
    assert output.failed
    markdown = output.text
    assert markdown.startswith("# fs\n")
    assert "unknown op" in markdown
    assert "still readable" in markdown
    tool = client.find_tool("fs")
    assert tool.model_output({}, output) == markdown
    rendered = tool.present({}, output).render()
    assert "unknown op" in rendered
    assert "still readable" in rendered
    assert "fs_model_output" not in rendered


def test_background_fs_failure_keeps_complete_markdown(tmp_path):
    (tmp_path / "good.txt").write_text("still readable\n")
    with Shutdown() as shutdown:
        finished = threading.Event()
        background = BackgroundWork(
            tmp_path,
            shutdown,
            shutdown_timeout_seconds=2,
            max_jobs=1,
            notify=lambda _name: finished.set(),
        )
        client = make_client(tmp_path)
        arguments = failed_batch()

        work = work_for(
            client.find_entry("fs"),
            split_tool_input(
                tmp_path,
                key="batch",
                expect={"expected_bytes": 10000},
                **arguments,
            ),
            tmp_path,
            shutdown=shutdown,
        )
        job = background.start(
            "primary", "fs", work.run, cancellation=Cancellation()
        )
        assert finished.wait(2)
        completed = background.completed_jobs()
    assert completed[0]["status"] == "error"
    text = (tmp_path / job["output_file"]).read_text()
    assert "unknown op" in text
    assert "still readable" in text
    assert "fs_model_output" not in text


def test_partial_patch_is_failed_but_remains_undoable(tmp_path):
    client = make_client(tmp_path)
    arguments = {
        "expect": {"expected_bytes": 10000},
        "ops": [
            {
                "key": "patch",
                "op": "patch",
                "document": (
                    "*** Begin Patch\n*** Add File: made.txt\n+created\n"
                    "*** Update File: absent.txt\n@@\n-old\n+new\n"
                    "*** End Patch"
                ),
            }
        ],
        "ripgrep_filter": "hide",
    }
    output = run_tool(client, "fs", arguments)
    assert output.failed
    assert "partial" in output.text
    assert (tmp_path / "made.txt").read_text() == "created\n"
    reverted = run_tool(
        client,
        "fs",
        {
            "expect": {"expected_bytes": 10000},
            "ops": [{"key": "undo", "op": "undo", "of": "patch"}],
        },
    )
    assert not reverted.failed
    assert not (tmp_path / "made.txt").exists()


def test_failed_batch_preserves_raw_display_and_rejection_artifact(
    tmp_path, capfdbinary
):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    raw = b"\x1b[31moriginal\xff\x1b[0m\n"
    path = directory / "raw.log"
    write_output(path, raw, kind="terminal")
    client = make_client(tmp_path)
    arguments = {
        "expect": {"expected_bytes": 10000},
        "ops": [
            {"key": "bad", "op": "unknown"},
            {"key": "raw", "op": "read", "path": str(path)},
        ],
        "ripgrep_filter": "hide",
    }
    output = run_tool(client, "fs", arguments)
    assert output.failed
    tool = client.find_tool("fs")
    display_xml(
        tool.present(arguments, output).render(),
        color=True,
        pygments_style=None,
        base_directory=tmp_path,
    )
    assert raw in capfdbinary.readouterr().out
    assert path.read_bytes() == raw
    rejected = evaluate_result(
        {"expected_time": 0},
        output,
        tmp_path,
        elapsed_seconds=100,
        deadline_expired=True,
    )
    assert rejected.failed
    report = json.loads(rejected.text)["rejected_tool_result"]
    assert (tmp_path / report["output_file"]).read_text() == output.text
