import subprocess
import sys
import threading

import pytest

from clive.constants import DIRECTORY_STATE_DIRECTORY
from clive.constants import DIRECTORY_STATE_FILENAME
from clive.directories import DirectoryState
from clive.directory_leases import directory_in_use
from clive.directory_leases import DirectoryLease
from clive.directory_leases import DirectoryRemoval
from clive.providers.http import Cancellation
from clive.session.background import BackgroundWork
from clive.tools.result import ToolResult
from clive.worker_thread import Shutdown


def test_directory_lease_blocks_removal_until_call_finishes(tmp_path):
    session = tmp_path / "session"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    with DirectoryLease(session, worktree):
        assert directory_in_use(session, worktree)
        with pytest.raises(ValueError, match="active call"):
            with DirectoryRemoval(session, worktree):
                pytest.fail("an active directory cannot be removed")
    assert not directory_in_use(session, worktree)
    with DirectoryRemoval(session, worktree):
        worktree.rmdir()


def test_removal_prevents_new_admission_before_directory_disappears(tmp_path):
    session = tmp_path / "session"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    with DirectoryRemoval(session, worktree):
        with pytest.raises(ValueError, match="in progress"):
            DirectoryLease(session, worktree)
        worktree.rmdir()
    with DirectoryLease(session, worktree):
        assert directory_in_use(session, worktree)


def test_child_and_parent_share_directory_usage_without_stack_coupling(
    tmp_path,
):
    session = tmp_path / "session"
    child_session = session / "agents" / "child"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    with DirectoryLease(child_session, worktree):
        assert directory_in_use(session, worktree)
        with pytest.raises(ValueError, match="active call"):
            with DirectoryRemoval(session, worktree):
                pytest.fail("the child still owns the directory")


def test_unrelated_active_directory_does_not_block_removal(tmp_path):
    session = tmp_path / "session"
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    with DirectoryLease(session, first):
        with DirectoryRemoval(session, second):
            second.rmdir()
    assert first.is_dir()


def test_running_child_protects_current_not_historical_directory(tmp_path):
    session = tmp_path / "session"
    main = tmp_path / "main"
    worktree = tmp_path / "worktree"
    main.mkdir()
    worktree.mkdir()
    state = DirectoryState(main, path=session / "agents/child/directories.json")
    with state.lease(session):
        state.push(str(worktree))
        with pytest.raises(ValueError, match="active call"):
            with DirectoryRemoval(session, worktree):
                pytest.fail("the running child is in this directory")
        state.push(str(main))
        with DirectoryRemoval(session, worktree):
            worktree.rmdir()
        with pytest.raises(
            ValueError, match="working directory does not exist"
        ):
            state.pop()
    assert state.snapshot()["stack"] == [str(worktree), str(main)]


@pytest.mark.parametrize("contents", [None, "invalid JSON"])
def test_unreadable_running_child_state_blocks_only_until_completion(
    tmp_path, contents
):
    session = tmp_path / "session"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    saved = session / "agents/child/directories.json"
    state = DirectoryState(worktree, path=saved)
    with state.lease(session):
        if contents is None:
            saved.unlink()
        else:
            saved.write_text(contents)
        with pytest.raises(ValueError, match="active directory state"):
            with DirectoryRemoval(session, worktree):
                pytest.fail("the running child's directory is unknown")
    with DirectoryRemoval(session, worktree):
        worktree.rmdir()


def test_push_cannot_publish_destination_while_removal_is_admitted(tmp_path):
    session = tmp_path / "session"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    state = DirectoryState(
        tmp_path,
        path=(
            session
            / DIRECTORY_STATE_DIRECTORY
            / "primary"
            / DIRECTORY_STATE_FILENAME
        ),
    )
    with DirectoryRemoval(session, worktree):
        with pytest.raises(ValueError, match="in progress"):
            state.push(str(worktree))
        assert state.snapshot()["stack"] == []
    state.push(str(worktree))
    assert state.snapshot()["cwd"] == str(worktree)


def test_fork_cannot_publish_state_while_removal_is_admitted(tmp_path):
    session = tmp_path / "session"
    state = DirectoryState(tmp_path, path=session / DIRECTORY_STATE_FILENAME)
    child = session / "agents" / "child" / DIRECTORY_STATE_FILENAME
    with DirectoryRemoval(session, tmp_path / "target"):
        with pytest.raises(ValueError, match="in progress"):
            state.fork(shared_history=True, path=child)
    assert not child.exists()


def test_exited_call_owner_requires_explicit_recovery_before_removal(tmp_path):
    session = tmp_path / "session"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys\n"
                "from clive.directory_leases import DirectoryLease\n"
                "DirectoryLease(sys.argv[1], sys.argv[2])"
            ),
            str(session),
            str(worktree),
        ],
        timeout=5,
        check=True,
    )
    with pytest.raises(ValueError, match="ownership is uncertain"):
        with DirectoryRemoval(session, worktree):
            pytest.fail("an exited owner may leave a running subprocess")


def test_background_completion_reports_captured_not_current_directory(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    state = DirectoryState(first)
    release = threading.Event()
    completed = threading.Event()

    def work(_cancel, _output_path):
        assert release.wait(2)
        return ToolResult("completed"), "success", 0

    with Shutdown() as shutdown:
        background = BackgroundWork(
            tmp_path,
            shutdown,
            shutdown_timeout_seconds=1,
            max_jobs=1,
            notify=lambda _name: completed.set(),
        )
        try:
            background.start(
                "primary",
                "work",
                work,
                cwd=state.snapshot()["cwd"],
                cancellation=Cancellation(),
            )
            assert background.processes("primary")["jobs"][0]["cwd"] == str(
                first
            )
            state.push(str(second))
            release.set()
            assert completed.wait(2)
            assert background.completed_jobs()[0]["cwd"] == str(first)
            assert str(first) in background.reminder("primary")
            assert str(second) not in background.reminder("primary")
        finally:
            release.set()
            background.close_jobs("primary", "work")
