import os
import select
import shlex
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import pytest

from clive.directories import DirectoryState
from clive.directory_leases import DirectoryLease
from clive.editing.undo import UndoManager
from clive.modes.base_text import BaseTextMode
from clive.output_artifacts import read_output_metadata
from clive.tools.arguments import split_tool_input
from clive.tools.arguments import ToolInputError
from clive.tools.worktree import WorktreeTool
from tests.tool_server import execute_tool


def git(root, *arguments):
    return (
        subprocess
        .run(
            ["git", *arguments],
            cwd=root,
            capture_output=True,
            check=True,
            timeout=5,
        )
        .stdout.decode()
        .strip()
    )


@pytest.fixture
def repository(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.name", "Test User")
    git(root, "config", "user.email", "test@example.invalid")
    (root / "tracked.txt").write_text("original\n")
    git(root, "add", "tracked.txt")
    git(root, "commit", "-m", "Initial")
    return root


@pytest.fixture
def ws_adapter(tmp_path):
    command = tmp_path / "ws-adapter"
    command.write_text(
        '#!/bin/sh\nset -eu\nbranch="$1"\nshift\nbase=""\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = --base ]; then base="$2"; shift 2; else shift; fi\n'
        "done\n"
        "common=$(git rev-parse --path-format=absolute --git-common-dir)\n"
        "root=${common%/.git}\n"
        'path="${root}-worktrees/$branch"\n'
        'git worktree add --quiet -b "$branch" "$path" "$base"\n'
        'printf "%s\\n" "$path"\n'
    )
    command.chmod(0o755)
    return [str(command)]


def make_tool(root, tmp_path, ws_adapter, **options):
    return WorktreeTool(
        root,
        tmp_path / "session",
        ws_command=ws_adapter,
        timeout_seconds=5,
        **options,
    )


def call(tool, action, *, cwd=None, **arguments):
    result = execute_tool(
        tool,
        {"action": action, **arguments, "cwd": cwd or "."},
        directory=tool._root,
    )
    return result.details


def prepare(tool):
    result = call(
        tool,
        "prepare",
        branch="small-change",
        base="main",
        authorization="prepare",
    )
    assert result["status"] == "ok", result
    return Path(result["worktree"])


def test_active_worktree_output_refuses_edits(repository, tmp_path, ws_adapter):
    ready = tmp_path / "ready.fifo"
    proceed = tmp_path / "proceed.fifo"
    os.mkfifo(ready)
    os.mkfifo(proceed)
    ready_fd = os.open(ready, os.O_RDWR | os.O_NONBLOCK)
    proceed_fd = os.open(proceed, os.O_RDWR | os.O_NONBLOCK)
    adapter = tmp_path / "wait-ws"
    adapter.write_text(
        "#!/bin/sh\n"
        f"printf ready > {shlex.quote(str(ready))}\n"
        f"read value < {shlex.quote(str(proceed))}\n"
        f'exec {shlex.quote(ws_adapter[0])} "$@"\n'
    )
    adapter.chmod(0o755)
    tool = make_tool(repository, tmp_path, [str(adapter)])
    session = tmp_path / "session"
    mode = BaseTextMode(
        repository,
        UndoManager(tmp_path / "undo"),
        session,
        (),
        max_read_bytes=10000,
    )

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                call,
                tool,
                "prepare",
                branch="small-change",
                base="main",
                authorization="prepare",
            )
            try:
                readable, _, _ = select.select([ready_fd], [], [], 5)
                assert readable
                assert os.read(ready_fd, 20) == b"ready"
                paths = [
                    path
                    for path in (session / "command_outputs").iterdir()
                    if not path.name.startswith(".")
                ]
                assert len(paths) == 1
                output = paths[0]
                before = output.read_bytes()
                first_line = before.decode().splitlines()[0]
                document = (
                    "*** Begin Patch\n"
                    f"*** Update File: {output}\n"
                    f"@@\n-{first_line}\n+edited\n"
                    "*** End Patch\n"
                )
                edited = mode.patch("edit", document, [])
                assert edited["status"] == "failed"
                assert "busy" in edited["files"][0]["reason"].lower()
                assert output.read_bytes() == before
            finally:
                os.write(proceed_fd, b"continue\n")
            result = future.result(timeout=5)
    finally:
        os.close(ready_fd)
        os.close(proceed_fd)

    assert result["status"] == "ok"
    assert output.read_bytes().startswith(before)
    assert read_output_metadata(output)["output_kind"] == "terminal"


def test_scoped_commit_and_fast_forward_keep_unrelated_work(
    repository, tmp_path, ws_adapter
):
    tool = make_tool(repository, tmp_path, ws_adapter)
    worktree = prepare(tool)
    (worktree / "tracked.txt").write_text("changed\n")
    (worktree / "unrelated.txt").write_text("keep\n")
    result = call(
        tool,
        "commit",
        branch="small-change",
        paths=["tracked.txt"],
        message="Update tracked",
        authorization="commit",
    )
    assert result["status"] == "ok", result
    assert git(worktree, "show", "HEAD:tracked.txt") == "changed"
    assert git(worktree, "status", "--porcelain") == "?? unrelated.txt"
    assert git(repository, "branch", "--show-current") == "main"
    integrated = call(
        tool,
        "integrate",
        branch="small-change",
        target="main",
        authorization="integrate",
        expected_commit=result["commit"],
    )
    assert integrated["status"] == "error"
    assert "dirty" in integrated["reason"]
    (worktree / "unrelated.txt").unlink()
    integrated = call(
        tool,
        "integrate",
        branch="small-change",
        target="main",
        authorization="integrate",
        expected_commit=result["commit"],
    )
    assert integrated["status"] == "ok", integrated
    assert (repository / "tracked.txt").read_text() == "changed\n"
    assert git(repository, "branch", "--show-current") == "main"
    removed = call(
        tool, "remove", branch="small-change", authorization="remove"
    )
    assert removed["status"] == "ok", removed


@pytest.mark.parametrize("action", ["prepare", "commit", "integrate", "remove"])
def test_mutation_requires_its_own_authorization(
    repository, tmp_path, ws_adapter, action
):
    tool = make_tool(repository, tmp_path, ws_adapter)
    result = call(tool, action, branch="small-change", base="main")
    assert result["status"] == "error"
    assert "authorization" in result["reason"]
    assert git(repository, "branch", "--list", "small-change") == ""


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"action": "prepare", "base": "main"}, "authorization"),
        ({"action": "prepare", "authorization": "prepare"}, "base revision"),
        ({"action": "commit", "authorization": "commit"}, "message"),
        ({"action": "integrate", "authorization": "integrate"}, "target"),
    ],
)
def test_worktree_rejects_malformed_requests_before_admission(
    repository, tmp_path, ws_adapter, fields, reason
):
    tool = make_tool(repository, tmp_path, ws_adapter)
    request = split_tool_input(repository, branch="small-change", **fields)

    with pytest.raises(ToolInputError, match=reason):
        tool.from_dict(*request)


@pytest.mark.parametrize("branch", ["feature/topic", "../outside", "@{-1}"])
def test_invalid_branch_does_not_create_worktree(
    repository, tmp_path, ws_adapter, branch
):
    tool = make_tool(repository, tmp_path, ws_adapter)
    result = call(
        tool, "prepare", branch=branch, base="main", authorization="prepare"
    )
    assert result["status"] == "error"
    assert not Path(f"{repository}-worktrees").exists()


def test_commit_refuses_unrelated_staged_content(
    repository, tmp_path, ws_adapter
):
    tool = make_tool(repository, tmp_path, ws_adapter)
    worktree = prepare(tool)
    original = git(worktree, "rev-parse", "HEAD")
    (worktree / "tracked.txt").write_text("changed\n")
    (worktree / "unrelated.txt").write_text("staged\n")
    git(worktree, "add", "unrelated.txt")
    result = call(
        tool,
        "commit",
        branch="small-change",
        paths=["tracked.txt"],
        message="Scoped",
        authorization="commit",
    )
    assert result["status"] == "error"
    assert git(worktree, "rev-parse", "HEAD") == original
    assert git(worktree, "diff", "--cached", "--name-only") == "unrelated.txt"


def test_integration_refuses_dirty_target_and_wrong_commit(
    repository, tmp_path, ws_adapter
):
    tool = make_tool(repository, tmp_path, ws_adapter)
    prepare(tool)
    (repository / "tracked.txt").write_text("local work\n")
    result = call(
        tool,
        "integrate",
        branch="small-change",
        target="main",
        authorization="integrate",
    )
    assert result["status"] == "error"
    assert (repository / "tracked.txt").read_text() == "local work\n"
    git(repository, "restore", "tracked.txt")
    result = call(
        tool,
        "integrate",
        branch="small-change",
        target="main",
        expected_commit="0" * 40,
        authorization="integrate",
    )
    assert result["status"] == "error"


def test_non_fast_forward_never_creates_conflicts_in_main(
    repository, tmp_path, ws_adapter
):
    tool = make_tool(repository, tmp_path, ws_adapter)
    worktree = prepare(tool)
    (worktree / "tracked.txt").write_text("branch\n")
    call(
        tool,
        "commit",
        branch="small-change",
        paths=["tracked.txt"],
        message="Branch",
        authorization="commit",
    )
    (repository / "tracked.txt").write_text("main\n")
    git(repository, "commit", "-am", "Concurrent main change")
    before = git(repository, "rev-parse", "HEAD")
    result = call(
        tool,
        "integrate",
        branch="small-change",
        target="main",
        authorization="integrate",
    )
    assert result["status"] == "error"
    assert git(repository, "rev-parse", "HEAD") == before
    assert git(repository, "ls-files", "--unmerged") == ""


def test_removal_preserves_worktree_with_live_ws_shell(
    repository, tmp_path, ws_adapter
):
    tool = make_tool(repository, tmp_path, ws_adapter)
    worktree = prepare(tool)
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    lock_root = (
        Path(runtime) / "ws"
        if runtime
        else Path(tempfile.gettempdir()) / f"ws-{os.getuid()}"
    )
    lock_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = lock_root / f"{quote(str(worktree), safe='')}.{os.getpid()}.lock"
    lock.touch(exist_ok=False)
    try:
        result = call(
            tool, "remove", branch="small-change", authorization="remove"
        )
        assert result["status"] == "error"
        assert worktree.is_dir()
    finally:
        lock.unlink()
    result = call(tool, "remove", branch="small-change", authorization="remove")
    assert result["status"] == "ok", result
    assert not worktree.exists()
    assert git(repository, "branch", "--list", "small-change")
    status = call(tool, "status", branch="small-change")
    assert status["status"] == "ok", status
    assert status["worktree_exists"] is False
    assert status["workflow_elapsed_seconds"] is not None


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value


def test_workflow_elapsed_is_owned_and_restart_does_not_invent_duration(
    repository, tmp_path, ws_adapter
):
    clock = Clock()
    tool = make_tool(repository, tmp_path, ws_adapter, clock=clock)
    prepare(tool)
    clock.value = 4.5
    result = call(tool, "status", branch="small-change")
    assert result["workflow_elapsed_seconds"] == 4.5
    assert result["workflow_started_at"].endswith("Z")
    restarted = make_tool(repository, tmp_path, ws_adapter)
    result = call(restarted, "status", branch="small-change")
    assert result["workflow_elapsed_seconds"] is None
    assert result["workflow_started_at"].endswith("Z")


def test_removal_refuses_call_cwd(repository, tmp_path, ws_adapter):
    tool = make_tool(repository, tmp_path, ws_adapter)
    worktree = prepare(tool)
    result = call(
        tool,
        "remove",
        branch="small-change",
        authorization="remove",
        cwd=str(worktree),
    )
    assert result["status"] == "error"
    assert "call working directory" in result["reason"]


@pytest.mark.parametrize("move_to_main", [False, True])
def test_finished_child_directory_does_not_block_removal(
    repository, tmp_path, ws_adapter, move_to_main
):
    tool = make_tool(repository, tmp_path, ws_adapter)
    worktree = prepare(tool)
    session = tmp_path / "session"
    state = DirectoryState(
        worktree, path=session / "agents/reviewer/directories.json"
    )
    with DirectoryLease(session, worktree):
        if move_to_main:
            state.push(str(repository))
        result = call(
            tool, "remove", branch="small-change", authorization="remove"
        )
        assert result["status"] == "error"
        assert "active call" in result["reason"]
        assert worktree.is_dir()

    # The completed child's resumable state still contains its old base.
    saved = state.snapshot()
    result = call(tool, "remove", branch="small-change", authorization="remove")
    assert result["status"] == "ok", result
    assert not worktree.exists()
    assert state.snapshot() == saved


def test_removal_refuses_directory_used_by_active_operation(
    repository, tmp_path, ws_adapter
):
    def in_use(path):
        return path.name == "small-change"

    tool = make_tool(repository, tmp_path, ws_adapter, directory_in_use=in_use)
    worktree = prepare(tool)
    result = call(tool, "remove", branch="small-change", authorization="remove")
    assert result["status"] == "error"
    assert worktree.is_dir()


def test_removal_refuses_live_directory_lease_until_call_finishes(
    repository, tmp_path, ws_adapter
):
    tool = make_tool(repository, tmp_path, ws_adapter)
    worktree = prepare(tool)
    with DirectoryLease(tmp_path / "session", worktree):
        result = call(
            tool, "remove", branch="small-change", authorization="remove"
        )
        assert result["status"] == "error"
        assert "active call" in result["reason"]
        assert worktree.is_dir()
    result = call(tool, "remove", branch="small-change", authorization="remove")
    assert result["status"] == "ok", result


def test_ws_failure_preserves_exact_terminal_bytes(repository, tmp_path):
    adapter = tmp_path / "failed-ws"
    adapter.write_text(
        "#!/bin/sh\nprintf '\\033[31mfailed\\377\\033[0m\\n'\nexit 7\n"
    )
    adapter.chmod(0o755)
    tool = make_tool(repository, tmp_path, [str(adapter)])
    result = call(
        tool,
        "prepare",
        branch="small-change",
        base="main",
        authorization="prepare",
    )
    assert result["status"] == "error"
    path = Path(result["output_path"])
    assert b"\x1b[31mfailed\xff\x1b[0m\n" in path.read_bytes()
    assert path.with_name(f".{path.name}.metadata.json").is_file()
    assert read_output_metadata(path)["output_kind"] == "terminal"


def test_ws_timeout_kills_and_reaps_process(repository, tmp_path):
    adapter = tmp_path / "stalled-ws"
    pid_path = tmp_path / "pid"
    adapter.write_text(
        f"#!/bin/sh\nprintf '%s' \"$$\" > '{pid_path}'\n"
        "printf '\\033[31mstarting\\377\\033[0m\\n' >&2\nexec sleep 60\n"
    )
    adapter.chmod(0o755)
    tool = WorktreeTool(
        repository,
        tmp_path / "session",
        ws_command=[str(adapter)],
        timeout_seconds=1,
    )
    result = call(
        tool,
        "prepare",
        branch="small-change",
        base="main",
        authorization="prepare",
    )
    assert result["status"] == "error"
    assert "timed out" in result["reason"]
    assert (
        b"\x1b[31mstarting\xff\x1b[0m\n"
        in Path(result["output_path"]).read_bytes()
    )
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_path.read_text()), 0)
