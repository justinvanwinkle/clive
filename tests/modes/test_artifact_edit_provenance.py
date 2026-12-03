import os
import select
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

from clive.constants import OUTPUT_INVALIDATION_SUFFIX
from clive.constants import OUTPUT_WRITE_LOCK_SUFFIX
from clive.editing.lsp_proposals import FileEdit
from clive.editing.undo import UndoManager
from clive.modes.base_text import BaseTextMode
from clive.output_artifacts import claim_output_writes
from clive.output_artifacts import declare_terminal_output
from clive.output_artifacts import invalidate_output_provenance
from clive.output_artifacts import is_output_provenance_path
from clive.output_artifacts import read_output_metadata
from clive.output_artifacts import record_output
from clive.providers.http import Cancellation
from clive.tools.shell import ShellExecutor
from tests.artifact_support import wait_for_artifact_bytes


def session_mode(tmp_path):
    sessions = tmp_path / "sessions"
    current = sessions / "20261027T1234Z_abcdefgh_session"
    current.mkdir(parents=True)
    workspace = tmp_path / "project"
    workspace.mkdir()
    manager = UndoManager(current / "undo")
    mode = BaseTextMode(workspace, manager, current, (), max_read_bytes=10000)
    return mode, manager, current, sessions, workspace


def terminal_path(session, data):
    artifact = record_output(session, data, kind="terminal")
    return Path(artifact["output_path"])


def update(path, before, after, *, move_to=None):
    move = "" if move_to is None else f"*** Move to: {move_to}\n"
    return (
        "*** Begin Patch\n"
        f"*** Update File: {path}\n"
        f"{move}@@\n-{before}\n+{after}\n"
        "*** End Patch\n"
    )


@contextmanager
def claimed_by_process(path):
    program = (
        "import sys\n"
        "from clive.output_artifacts import claim_output_writes\n"
        "with claim_output_writes([sys.argv[1]]):\n"
        "    print('ready', flush=True)\n"
        "    sys.stdin.buffer.read(1)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", program, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdin = process.stdin
    stdout = process.stdout
    assert stdin is not None and stdout is not None
    try:
        readable, _, _ = select.select([stdout], [], [], 5)
        assert readable, "artifact claimant did not become ready"
        assert stdout.readline() == b"ready\n"
        yield
    finally:
        try:
            stdin.write(b"x")
            stdin.flush()
        except BrokenPipeError:
            pass
        try:
            _, errors = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=5)
            raise
        assert process.returncode == 0, errors.decode(errors="replace")


@pytest.mark.parametrize(
    "owner", ["current", "child", "saved", "saved_child", "foreign"]
)
def test_edit_marks_owned_output_unknown_and_preserves_model_content(
    tmp_path, owner
):
    mode, _manager, current, sessions, _workspace = session_mode(tmp_path)
    saved = sessions / "20261027T1235Z_bcdefghj_session"
    owners = {
        "current": current,
        "child": current / "agents" / "worker",
        "saved": saved,
        "saved_child": saved / "agents" / "worker",
        "foreign": tmp_path
        / "another-root"
        / "20261027T1236Z_defghjkm_session",
    }
    session = owners[owner]
    path = terminal_path(session, b"native output\n")
    replacement = '{"secret":"structured-result"}'
    before = mode.read("before", str(path))
    assert (
        Path(before["raw_output_paths"][0]).read_bytes() == b"native output\n"
    )

    result = mode.patch("edit", update(path, "native output", replacement), [])

    assert result["status"] == "applied"
    assert path.read_text() == replacement + "\n"
    assert read_output_metadata(path)["output_kind"] == "unknown"
    for value, selection in (
        (str(path), {}),
        (str(path), {"head": 1}),
        (str(path.with_name(path.name[:-1] + "?")), {}),
    ):
        reread = mode.read("read", value, **selection)
        assert replacement in reread["content"]
        assert reread["output_kind"] == "unknown"
        assert "raw_output_paths" not in reread


def test_unrelated_project_command_outputs_remain_editable(tmp_path):
    mode, _manager, _current, sessions, workspace = session_mode(tmp_path)
    path = workspace / "command_outputs" / "file.txt"
    path.parent.mkdir()
    path.write_text("before\n")
    unrelated = sessions / "some_project" / "command_outputs" / "other.txt"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text("before\n")

    for index, target in enumerate((path, unrelated)):
        result = mode.patch(
            f"edit-{index}", update(target, "before", "after"), []
        )
        assert result["status"] == "applied"
        assert target.read_text() == "after\n"
        assert "output_kind" not in mode.read("read", str(target))


def test_edit_during_running_command_reports_busy_then_succeeds(tmp_path):
    mode, _manager, current, _sessions, workspace = session_mode(tmp_path)
    shell = ShellExecutor(
        workspace, current, timeout_seconds=5, max_output_bytes=10000
    )
    output = shell.reserve_output()
    proceed = tmp_path / "proceed.fifo"
    os.mkfifo(proceed)
    proceed_fd = os.open(proceed, os.O_RDWR | os.O_NONBLOCK)
    program = (
        "import sys\n"
        "print('first', flush=True)\n"
        "with open(sys.argv[1], 'r') as proceed: proceed.read(1)\n"
        "print('second', flush=True)\n"
    )
    replacement = '{"secret":"structured-result"}'

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                shell.execute,
                "run",
                [sys.executable, "-c", program, str(proceed)],
                Cancellation(),
                output_path=output,
            )
            try:
                wait_for_artifact_bytes(output, b"first\n", timeout=2)
                result = mode.patch(
                    "edit", update(output, "first", replacement), []
                )
                assert result["status"] == "failed"
                assert "busy" in result["files"][0]["reason"].lower()
                assert output.read_text() == "first\n"
                assert read_output_metadata(output)["output_kind"] == "terminal"
            finally:
                os.write(proceed_fd, b"x")
            assert future.result(timeout=5)["status"] == "ok"
    finally:
        os.close(proceed_fd)

    assert output.read_text() == "first\nsecond\n"
    result = mode.patch("after-run", update(output, "first", replacement), [])
    assert result["status"] == "applied"
    assert output.read_text() == replacement + "\nsecond\n"
    assert read_output_metadata(output)["output_kind"] == "unknown"
    assert "raw_output_paths" not in mode.read("read", str(output))


def test_move_invalidates_both_owned_source_and_destination(tmp_path):
    mode, _manager, current, _sessions, _workspace = session_mode(tmp_path)
    source = terminal_path(current, b"before\n")
    target = terminal_path(current, b"old\n")
    target.unlink()

    result = mode.patch(
        "move", update(source, "before", "after", move_to=target), []
    )

    assert result["status"] == "applied"
    assert not source.exists()
    assert target.read_text() == "after\n"
    assert read_output_metadata(target)["output_kind"] == "unknown"
    assert "raw_output_paths" not in mode.read("read", str(target))
    source.touch()
    with pytest.raises(ValueError, match="invalidated"):
        declare_terminal_output(source)


def test_delete_then_add_cannot_reuse_terminal_provenance(tmp_path):
    mode, _manager, current, _sessions, _workspace = session_mode(tmp_path)
    path = terminal_path(current, b"before\n")
    delete = f"*** Begin Patch\n*** Delete File: {path}\n*** End Patch\n"
    add = (
        f"*** Begin Patch\n*** Add File: {path}\n+replacement\n*** End Patch\n"
    )

    assert mode.patch("delete", delete, [])["status"] == "applied"
    assert mode.patch("add", add, [])["status"] == "applied"

    assert path.read_text() == "replacement\n"
    assert read_output_metadata(path)["output_kind"] == "unknown"
    assert "raw_output_paths" not in mode.read("read", str(path))


@pytest.mark.parametrize("kind", ["metadata", "invalidation", "lock"])
def test_provenance_files_cannot_be_edited_directly(tmp_path, kind):
    mode, _manager, current, _sessions, workspace = session_mode(tmp_path)
    path = terminal_path(current, b"before\n")
    metadata = path.with_name(f".{path.name}.metadata.json")
    invalidate_output_provenance(path)
    if kind == "metadata":
        target = metadata
    elif kind == "invalidation":
        target = path.with_name(f".{path.name}{OUTPUT_INVALIDATION_SUFFIX}")
    else:
        target = path.with_name(f".{path.name}{OUTPUT_WRITE_LOCK_SUFFIX}")
    assert is_output_provenance_path(target)
    original = target.read_bytes()
    delete = f"*** Begin Patch\n*** Delete File: {target}\n*** End Patch\n"

    result = mode.patch("delete", delete, [])

    assert result["status"] == "failed"
    assert "provenance" in result["files"][0]["reason"]
    assert target.read_bytes() == original

    source = workspace / "source.txt"
    source.write_text("before\n")
    target.unlink()
    move = mode.patch(
        "move", update(source, "before", "after", move_to=target), []
    )
    assert move["status"] == "failed"
    assert source.read_text() == "before\n"
    assert not target.exists()


def test_symlink_to_provenance_cannot_bypass_guard(tmp_path):
    mode, _manager, current, _sessions, workspace = session_mode(tmp_path)
    path = terminal_path(current, b"before\n")
    metadata = path.with_name(f".{path.name}.metadata.json")
    link = workspace / "link.txt"
    link.symlink_to(metadata)
    original = metadata.read_bytes()
    delete = f"*** Begin Patch\n*** Delete File: {link}\n*** End Patch\n"

    result = mode.patch("delete", delete, [])

    assert result["status"] == "failed"
    assert metadata.read_bytes() == original


def test_output_symlink_cannot_edit_or_claim_external_source(tmp_path):
    mode, _manager, current, _sessions, workspace = session_mode(tmp_path)
    source = workspace / "source.txt"
    source.write_text("before\n")
    output_directory = current / "command_outputs"
    output_directory.mkdir()
    link = output_directory / "link.log"
    link.symlink_to(source)

    result = mode.patch("edit-link", update(link, "before", "after"), [])

    assert result["status"] == "failed"
    assert source.read_text() == "before\n"
    assert not source.with_name(
        f".{source.name}{OUTPUT_WRITE_LOCK_SUFFIX}"
    ).exists()


def test_workspace_symlink_to_artifact_uses_artifact_claim(tmp_path):
    mode, _manager, current, _sessions, workspace = session_mode(tmp_path)
    target = terminal_path(current, b"before\n")
    link = workspace / "link.txt"
    link.symlink_to(target)
    document = update(link, "before", "after")

    with claimed_by_process(target):
        result = mode.patch("busy", document, [])

    assert result["status"] == "failed"
    assert "busy" in result["files"][0]["reason"].lower()
    assert target.read_text() == "before\n"
    assert read_output_metadata(target)["output_kind"] == "terminal"
    assert mode.patch("retry", document, [])["status"] == "applied"
    assert target.read_text() == "after\n"
    assert read_output_metadata(target)["output_kind"] == "unknown"


def test_unknown_artifact_cannot_gain_metadata_via_fs_add(tmp_path):
    mode, _manager, current, _sessions, _workspace = session_mode(tmp_path)
    path = current / "command_outputs" / "unknown.log"
    path.parent.mkdir(parents=True)
    path.write_text('{"private":"structured-result"}')
    metadata = path.with_name(f".{path.name}.metadata.json")
    document = (
        "*** Begin Patch\n"
        f"*** Add File: {metadata}\n"
        '+{"output_kind":"terminal"}\n'
        "*** End Patch\n"
    )

    result = mode.patch("forge", document, [])

    assert result["status"] == "failed"
    assert "provenance" in result["files"][0]["reason"]
    assert not metadata.exists()
    assert read_output_metadata(path)["output_kind"] == "unknown"


def test_undo_cannot_modify_old_provenance_record(tmp_path):
    mode, manager, current, _sessions, _workspace = session_mode(tmp_path)
    path = terminal_path(current, b"before\n")
    metadata = path.with_name(f".{path.name}.metadata.json")
    after = metadata.read_text()
    assert manager.remember("old-metadata-edit", [(metadata, "old\n", after)])

    result = mode.undo("undo", "old-metadata-edit", [])

    assert result["status"] == "error"
    assert "provenance" in result["reason"]
    assert metadata.read_text() == after
    assert manager.keys() == frozenset({"old-metadata-edit"})


def test_undo_of_legacy_edit_invalidates_owned_output(tmp_path):
    mode, manager, current, _sessions, _workspace = session_mode(tmp_path)
    path = terminal_path(current, b"before\n")
    path.write_text("after\n")
    # This record models an edit saved before provenance invalidation existed.
    assert manager.remember("legacy", [(path, "before\n", "after\n")])

    result = mode.undo("undo", "legacy", [])

    assert result["status"] == "reverted"
    assert path.read_text() == "before\n"
    assert read_output_metadata(path)["output_kind"] == "unknown"
    assert "raw_output_paths" not in mode.read("read", str(path))


def test_unrelated_undo_conflict_does_not_invalidate_output(tmp_path):
    mode, manager, current, _sessions, workspace = session_mode(tmp_path)
    path = terminal_path(current, b"after\n")
    other = workspace / "other.txt"
    other.write_text("conflict\n")
    assert manager.remember(
        "legacy", [(path, "before\n", "after\n"), (other, "old\n", "new\n")]
    )

    result = mode.undo("undo", "legacy", [])

    assert result["status"] == "conflict"
    assert read_output_metadata(path)["output_kind"] == "terminal"
    assert path.read_text() == "after\n"
    assert manager.keys() == frozenset({"legacy"})


def test_busy_undo_claim_precedes_conflict_planning(tmp_path):
    mode, manager, current, _sessions, workspace = session_mode(tmp_path)
    output = terminal_path(current, b"after\n")
    source = workspace / "source.txt"
    source.write_text("conflict\n")
    assert manager.remember(
        "edit", [(output, "before\n", "after\n"), (source, "old\n", "new\n")]
    )

    with claimed_by_process(output):
        result = mode.undo("undo", "edit", [])

    assert result["status"] == "error"
    assert "busy" in result["reason"].lower()
    assert output.read_bytes() == b"after\n"
    assert read_output_metadata(output)["output_kind"] == "terminal"
    assert source.read_text() == "conflict\n"
    assert manager.keys() == frozenset({"edit"})

    assert mode.undo("conflict", "edit", [])["status"] == "conflict"
    source.write_text("new\n")
    assert mode.undo("retry", "edit", [])["status"] == "reverted"
    assert output.read_bytes() == b"before\n"
    assert read_output_metadata(output)["output_kind"] == "unknown"
    assert source.read_text() == "old\n"


def test_busy_multi_artifact_undo_releases_acquired_claims(tmp_path):
    mode, manager, current, _sessions, _workspace = session_mode(tmp_path)
    paths = sorted(terminal_path(current, b"after\n") for _ in range(2))
    assert manager.remember(
        "edit", [(path, "before\n", "after\n") for path in paths]
    )

    with claimed_by_process(paths[1]):
        result = mode.undo("undo", "edit", [])
        with claim_output_writes((paths[0],)):
            pass

    assert result["status"] == "error"
    assert "busy" in result["reason"].lower()
    assert manager.keys() == frozenset({"edit"})
    for path in paths:
        assert path.read_bytes() == b"after\n"
        assert read_output_metadata(path)["output_kind"] == "terminal"

    assert mode.undo("retry", "edit", [])["status"] == "reverted"
    for path in paths:
        assert path.read_bytes() == b"before\n"
        assert read_output_metadata(path)["output_kind"] == "unknown"


def test_busy_missing_move_destination_preserves_source(tmp_path):
    mode, _manager, current, _sessions, workspace = session_mode(tmp_path)
    source = workspace / "source.txt"
    source.write_text("before\n")
    target = current / "command_outputs" / "destination.log"
    document = update(source, "before", "after", move_to=target)

    with claimed_by_process(target):
        result = mode.patch("move", document, [])

    assert result["status"] == "failed"
    assert "busy" in result["files"][0]["reason"].lower()
    assert source.read_text() == "before\n"
    assert not target.exists()

    assert mode.patch("retry", document, [])["status"] == "applied"
    assert not source.exists()
    assert target.read_text() == "after\n"
    assert read_output_metadata(target)["output_kind"] == "unknown"


def test_busy_section_does_not_block_unrelated_patch_section(tmp_path):
    mode, _manager, current, _sessions, workspace = session_mode(tmp_path)
    output = terminal_path(current, b"terminal\n")
    source = workspace / "source.txt"
    source.write_text("before\n")
    document = (
        "*** Begin Patch\n"
        f"*** Update File: {output}\n@@\n-terminal\n+changed\n"
        f"*** Update File: {source}\n@@\n-before\n+after\n"
        "*** End Patch"
    )

    with claimed_by_process(output):
        result = mode.patch("mixed", document, [])

    assert result["status"] == "partial"
    assert "busy" in result["files"][0]["reason"].lower()
    assert output.read_bytes() == b"terminal\n"
    assert read_output_metadata(output)["output_kind"] == "terminal"
    assert source.read_text() == "after\n"


def test_exact_edit_claims_before_checking_contents(tmp_path):
    mode, _manager, current, _sessions, _workspace = session_mode(tmp_path)
    output = terminal_path(current, b"actual\n")
    edit = FileEdit(output, "old\n", "changed\n", None)

    with claimed_by_process(output):
        result = mode.replace_files("guarded", (edit,), [])

    assert result["status"] == "error"
    assert "busy" in result["reason"].lower()
    assert output.read_bytes() == b"actual\n"
    assert read_output_metadata(output)["output_kind"] == "terminal"
