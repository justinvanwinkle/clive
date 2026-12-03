import base64
import json
from contextlib import nullcontext

import pytest

from clive.editing.patch import apply_update
from clive.editing.patch import parse_document
from clive.editing.patch import PatchError
from clive.editing.undo import UndoConflict
from clive.editing.undo import UndoManager
from clive.providers.http import Cancellation
from clive.tool_expectation import evaluate_result
from clive.tools.result import ToolResult
from clive.tools.ripgrep import RipgrepExecutor
from clive.tools.tool import tool_failure_summary


@pytest.mark.parametrize("ending", ["", "\n"])
def test_eof_marker_selects_tail_with_or_without_final_newline(ending):
    hunks = parse_document(
        "*** Begin Patch\n*** Update File: f\n@@\n-same\n+last\n"
        "*** End of File\n*** End Patch"
    )[0]["hunks"]
    assert apply_update("same\nmiddle\nsame" + ending, hunks) == (
        "same\nmiddle\nlast" + ending
    )
    with pytest.raises(PatchError):
        apply_update("same\nmiddle\nother" + ending, hunks)


def test_repeated_file_undo_conflict_leaves_every_file_unchanged(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.write_text("third\n")
    second.write_text("outside edit\n")
    undo = UndoManager(tmp_path / "undo")
    undo.remember(
        "edit",
        [
            (second, "original\n", "changed\n"),
            (first, "first\n", "second\n"),
            (first, "second\n", "third\n"),
        ],
    )
    with pytest.raises(UndoConflict):
        undo.undo(
            "edit", claim_writes=nullcontext, prepare_write=lambda _: None
        )
    assert first.read_text() == "third\n"
    assert second.read_text() == "outside edit\n"


def test_undo_repeated_creation_and_deletion_restores_absence(tmp_path):
    path = tmp_path / "temporary"
    undo = UndoManager(tmp_path / "undo")
    undo.remember("edit", [(path, None, "text\n"), (path, "text\n", None)])
    undo.undo("edit", claim_writes=nullcontext, prepare_write=lambda _: None)
    assert not path.exists()


@pytest.mark.parametrize("maximum", [0, 3, 4])
def test_output_cap_preserves_artifact_and_complete_expectation_count(
    tmp_path, maximum
):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    path = directory / "test_output.log"
    path.write_bytes(b"abcd")
    details = {"output_path": str(path), "max_output_bytes": maximum}
    owned = ToolResult(
        json.dumps(details), artifact_path=str(path), details=details
    )
    accepted = json.loads(
        evaluate_result(
            {"expected_bytes": 100},
            owned,
            tmp_path,
            elapsed_seconds=0,
            deadline_expired=False,
        ).text
    )
    assert path.read_bytes() == b"abcd"
    if maximum < 4:
        assert accepted["output"] == (
            "abcd"[:maximum] + f"\n[output truncated at {maximum} bytes]"
        )
    else:
        assert accepted["output"] == "abcd"
    rejected = json.loads(
        evaluate_result(
            {"expected_time": 0},
            owned,
            tmp_path,
            elapsed_seconds=100,
            deadline_expired=True,
        ).text
    )
    assert rejected["rejected_tool_result"]["actual"]["bytes"] == 4


def test_explicit_failure_uses_status_when_no_reason_is_available():
    result = ToolResult.from_details({"status": "timeout"}, failed=True)
    assert tool_failure_summary(result) == "timeout"


def test_success_result_does_not_treat_error_payload_as_failure():
    details = {"status": "error", "error": "application payload"}
    result = ToolResult.from_details(details)
    assert not result.failed
    assert tool_failure_summary(result) is None


def test_ripgrep_retains_non_utf8_bytes_and_byte_offsets(tmp_path):
    data = b"\xffneedle\xff\n"
    (tmp_path / "legacy.txt").write_bytes(data)
    executor = RipgrepExecutor(
        tmp_path, lambda: ["rg"], timeout_seconds=5, max_output_bytes=100000
    )
    result = executor.search("needle", Cancellation())

    assert result["status"] == "ok"
    (match,) = result["matches"]
    assert match["path"] == "legacy.txt"
    assert base64.b64decode(match["bytes"]) == data
    assert match["text"] == "\ufffdneedle\ufffd"
    assert match["column"] == 2
    assert match["submatches"] == [{"start": 1, "end": 7, "text": "needle"}]
