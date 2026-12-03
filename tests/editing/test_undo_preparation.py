from contextlib import nullcontext

import pytest

from clive.editing.undo import UndoConflict
from clive.editing.undo import UndoManager

REPEATED_SECTIONS = """section
value
end
section
value
end
"""


def test_failed_preparation_keeps_all_files_and_undo_entry(tmp_path):
    manager = UndoManager(tmp_path / "undo")
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_text("new first\n")
    second.write_text("new second\n")
    assert manager.remember(
        "edit",
        [
            (first, "old first\n", "new first\n"),
            (second, "old second\n", "new second\n"),
        ],
    )

    def fail_preparation(_paths):
        message = "cannot prepare artifact metadata"
        raise OSError(message)

    with pytest.raises(OSError, match="cannot prepare"):
        manager.undo(
            "edit", claim_writes=nullcontext, prepare_write=fail_preparation
        )

    assert first.read_text() == "new first\n"
    assert second.read_text() == "new second\n"
    assert manager.keys() == frozenset({"edit"})


def test_conflict_does_not_start_preparation(tmp_path):
    manager = UndoManager(tmp_path / "undo")
    path = tmp_path / "file.txt"
    path.write_text("changed\n")
    assert manager.remember("edit", [(path, "old\n", "new\n")])
    marker = tmp_path / "preparation-started"

    def prepare(_paths):
        marker.touch()

    with pytest.raises(UndoConflict):
        manager.undo("edit", claim_writes=nullcontext, prepare_write=prepare)

    assert not marker.exists()
    assert path.read_text() == "changed\n"
    assert manager.keys() == frozenset({"edit"})


def test_immediate_undo_restores_line_in_original_section(tmp_path):
    manager = UndoManager(tmp_path / "undo")
    path = tmp_path / "file.txt"
    head, _, tail = REPEATED_SECTIONS.rpartition("value\n")
    after = head + tail
    path.write_text(after)
    assert manager.remember("edit", [(path, REPEATED_SECTIONS, after)])

    manager.undo("edit", claim_writes=nullcontext, prepare_write=tuple)

    assert path.read_text() == REPEATED_SECTIONS
    assert not manager.keys()


def test_partial_undo_after_restart_retries_only_unfinished_files(tmp_path):
    history = tmp_path / "undo"
    manager = UndoManager(history)
    deleted = tmp_path / "parent" / "deleted.txt"
    edited = tmp_path / "edited.txt"
    edited.write_text("new\n")
    assert manager.remember(
        "edit", [(deleted, "original\n", None), (edited, "old\n", "new\n")]
    )
    # The file at the parent path prevents recreation of the deleted file.
    deleted.parent.write_text("not a directory")
    with pytest.raises(OSError):
        manager.undo("edit", claim_writes=nullcontext, prepare_write=tuple)
    assert edited.read_text() == "old\n"

    deleted.parent.unlink()
    edited.write_text("my later edit\n")
    reopened = UndoManager(history)
    changes = reopened.undo(
        "edit", claim_writes=nullcontext, prepare_write=tuple
    )
    assert [change["path"] for change in changes] == [str(deleted)]
    assert deleted.read_text() == "original\n"
    assert edited.read_text() == "my later edit\n"
    assert not reopened.keys()
