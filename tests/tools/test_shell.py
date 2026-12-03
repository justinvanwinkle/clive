import io
import os
import re
import shlex
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from clive.editing.undo import UndoManager
from clive.modes.base_text import BaseTextMode
from clive.output_artifacts import claim_output_writes
from clive.output_artifacts import invalidate_output_provenance
from clive.output_artifacts import read_output_metadata
from clive.output_artifacts import record_output
from clive.providers.http import Cancellation
from clive.tools.shell import _display_bytes_within_budget
from clive.tools.shell import run_shell_command
from clive.tools.shell import ShellExecutor
from tests.artifact_support import wait_for_artifact_bytes

OUTPUT_NAME = r"[abcdefghjkmnprstuvwxyz]{8}_output\.log"


def make_executor(tmp_path, **options):
    options.setdefault("timeout_seconds", 120)
    options.setdefault("max_output_bytes", 10000)
    return ShellExecutor(tmp_path, tmp_path, **options)


def output_bytes(result):
    return Path(result["output_path"]).read_bytes()


@pytest.fixture
def custom_command(tmp_path, monkeypatch):
    directory = tmp_path / "user-bin"
    directory.mkdir()
    command = directory / "clive-env-probe"
    command.write_text('#!/bin/sh\nprintf "%s\\n" "$CLIVE_ENV_PROBE"\n')
    command.chmod(0o755)
    monkeypatch.setenv("PATH", str(directory), prepend=os.pathsep)
    monkeypatch.setenv("CLIVE_ENV_PROBE", "inherited-value")
    return command.name


def test_shell_executor_runs_argument_list_in_workspace(tmp_path):
    result = make_executor(tmp_path).execute(
        "shell",
        [
            sys.executable,
            "-c",
            "import os; print(os.getcwd()); raise SystemExit(7)",
        ],
        Cancellation(),
    )

    assert result["status"] == "failed"
    assert result["exit_code"] == 7
    assert result["elapsed_ms"] >= 0
    assert output_bytes(result) == f"{tmp_path}\n".encode()


def test_shell_executor_reports_elapsed_wall_time(tmp_path):
    result = make_executor(tmp_path).execute(
        "shell",
        [sys.executable, "-c", "import time; time.sleep(0.05)"],
        Cancellation(),
    )

    assert result["status"] == "ok"
    assert result["elapsed_ms"] >= 40


def test_shell_executor_reports_spawn_failure_time(tmp_path):
    result = make_executor(tmp_path).execute(
        "shell", ["clive-command-that-does-not-exist"], Cancellation()
    )

    assert result["status"] == "error"
    assert "clive-command-that-does-not-exist" in result["reason"]
    assert result["elapsed_ms"] >= 0


def test_shell_executor_disables_interactive_paging(tmp_path, monkeypatch):
    monkeypatch.setenv("PAGER", "less")
    monkeypatch.setenv("GIT_PAGER", "delta")
    result = make_executor(tmp_path).execute(
        "shell",
        [
            sys.executable,
            "-c",
            "import os; print(os.environ['PAGER'], os.environ['GIT_PAGER'])",
        ],
        Cancellation(),
    )

    assert output_bytes(result) == b"cat cat\n"


@pytest.mark.parametrize("use_zsh", [False, True], ids=["direct", "zsh"])
def test_shell_executor_inherits_environment_and_path(
    tmp_path, custom_command, use_zsh
):
    command = ["zsh", "-c", custom_command] if use_zsh else [custom_command]
    result = make_executor(tmp_path).execute("shell", command, Cancellation())

    assert result["status"] == "ok"
    assert output_bytes(result) == b"inherited-value\n"


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("import os; print(os.isatty(1), os.isatty(2))", b"True True\n"),
        (
            "import os; os.write(1, b'before\\x1b]10;?\\x07\\x1b[cafter')",
            b"beforeafter",
        ),
    ],
    ids=["stdout-and-stderr-are-ttys", "unanswerable-queries-are-consumed"],
)
def test_shell_executor_terminal_output(tmp_path, script, expected):
    result = make_executor(tmp_path).execute(
        "shell", [sys.executable, "-c", script], Cancellation()
    )

    assert output_bytes(result) == expected


def test_shell_executor_times_out_with_partial_output(tmp_path):
    executor = make_executor(tmp_path, timeout_seconds=0.2)

    result = executor.execute(
        "shell", ["zsh", "-c", "print -r -- early; sleep 5"], Cancellation()
    )

    assert result["status"] == "timeout"
    assert result["elapsed_ms"] >= 150
    assert b"early" in output_bytes(result)


def test_shell_executor_records_whole_output_as_raw_artifact(tmp_path):
    executor = make_executor(tmp_path, max_output_bytes=10)

    result = executor.execute(
        "shell", ["printf", "123456789012345"], Cancellation()
    )

    assert output_bytes(result) == b"123456789012345"
    assert "output" not in result
    assert "truncated" not in result
    assert Path(result["output_path"]).parent.name == "command_outputs"
    assert re.fullmatch(OUTPUT_NAME, Path(result["output_path"]).name)


@pytest.mark.parametrize("reserved", [False, True])
def test_shell_output_is_declared_terminal_and_keeps_exact_bytes(
    tmp_path, reserved
):
    executor = make_executor(tmp_path)
    path = executor.reserve_output() if reserved else None
    if path is not None:
        sidecar = path.with_name(f".{path.name}.metadata.json")
        assert sidecar.is_file()
        assert read_output_metadata(path)["output_kind"] == "terminal"
    raw = b'\x1b[31m{"status":"ok"}\xff\x1b[0m\n'

    result = executor.execute(
        "shell",
        [sys.executable, "-c", f"import os; os.write(1, {raw!r})"],
        Cancellation(),
        output_path=path,
    )

    assert result["status"] == "ok"
    path = Path(result["output_path"])
    assert path.read_bytes() == raw
    assert path.with_name(f".{path.name}.metadata.json").is_file()
    assert read_output_metadata(path)["output_kind"] == "terminal"


def test_shell_does_not_relabel_or_modify_a_text_artifact(tmp_path):
    artifact = record_output(tmp_path, b"original", kind="text")
    path = Path(artifact["output_path"])
    marker = tmp_path / "command-ran"

    result = make_executor(tmp_path).execute(
        "shell",
        [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"],
        Cancellation(),
        output_path=path,
    )

    assert result["status"] == "error"
    assert not marker.exists()
    assert path.read_bytes() == b"original"
    assert read_output_metadata(path)["output_kind"] == "text"


def test_shell_refuses_busy_output_before_starting_command(tmp_path):
    executor = make_executor(tmp_path)
    path = executor.reserve_output()
    marker = tmp_path / "command-ran"

    with claim_output_writes((path,)):
        result = executor.execute(
            "shell",
            [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"],
            Cancellation(),
            output_path=path,
        )

    assert result["status"] == "error"
    assert "busy" in result["reason"].lower()
    assert not marker.exists()
    assert path.read_bytes() == b""


def test_shell_does_not_overwrite_an_edited_reservation(tmp_path):
    executor = make_executor(tmp_path)
    path = executor.reserve_output()
    invalidate_output_provenance(path)
    path.write_bytes(b'edited {"private":"result"}')
    marker = tmp_path / "command-ran"

    result = executor.execute(
        "shell",
        [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"],
        Cancellation(),
        output_path=path,
    )

    assert result["status"] == "error"
    assert not marker.exists()
    assert path.read_bytes() == b'edited {"private":"result"}'


def test_fs_edit_refuses_active_shell_output_without_losing_bytes(tmp_path):
    executor = make_executor(tmp_path, timeout_seconds=5)
    path = executor.reserve_output()
    mode = BaseTextMode(
        tmp_path,
        UndoManager(tmp_path / "undo"),
        tmp_path,
        (),
        max_read_bytes=10000,
    )
    proceed = tmp_path / "proceed.fifo"
    os.mkfifo(proceed)
    proceed_fd = os.open(proceed, os.O_RDWR | os.O_NONBLOCK)
    program = (
        "import sys\n"
        "print('before', flush=True)\n"
        "with open(sys.argv[1], 'r') as proceed: proceed.read(1)\n"
        "print('after', flush=True)\n"
    )
    patch = (
        "*** Begin Patch\n"
        f"*** Update File: {path}\n"
        "@@\n-before\n+edited\n"
        "*** End Patch\n"
    )

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                executor.execute,
                "shell",
                [sys.executable, "-c", program, str(proceed)],
                Cancellation(),
                output_path=path,
            )
            try:
                wait_for_artifact_bytes(path, b"before\n", timeout=2)
                edited = mode.patch("edit", patch, [])
                assert edited["status"] == "failed"
                assert "busy" in edited["files"][0]["reason"].lower()
                assert path.read_bytes() == b"before\n"
            finally:
                os.write(proceed_fd, b"x")
            result = future.result(timeout=5)
    finally:
        os.close(proceed_fd)

    assert result["status"] == "ok"
    assert path.read_bytes() == b"before\nafter\n"


@pytest.fixture
def run_logged_shell(tmp_path):
    def run(command, *, max_output_bytes=10000):
        displayed = []
        with (tmp_path / "shell.log").open("w") as log:
            result = run_shell_command(
                command,
                log,
                tmp_path,
                cancel=Cancellation(),
                max_output_bytes=max_output_bytes,
                emit=displayed.append,
            )
        return result, b"".join(displayed)

    return run


def test_run_shell_command_displays_and_records_merged_output(
    tmp_path, run_logged_shell
):
    result, displayed = run_logged_shell("printf 'out\\n'; printf 'err\\n' >&2")
    exit_code, output_path, shown, truncated = result

    assert exit_code == 0
    assert not truncated
    assert shown == len("out\nerr\n")
    assert displayed == b"out\nerr\n"
    assert (tmp_path / "shell.log").read_text() == "out\nerr\n"
    assert output_path.read_text() == "out\nerr\n"
    assert output_path.parent == tmp_path / "command_outputs"
    assert re.fullmatch(OUTPUT_NAME, output_path.name)


def test_run_shell_command_bounds_display_but_not_the_file(run_logged_shell):
    result, displayed = run_logged_shell(
        "printf '123456789012345'", max_output_bytes=10
    )
    _, output_path, shown, truncated = result

    assert truncated
    assert shown == 10
    assert displayed == b"1234567890\n[output truncated at 10 bytes]\n"
    assert output_path.read_text() == "123456789012345"


def test_run_shell_command_uses_zsh(run_logged_shell):
    (exit_code, output_path, _, _), displayed = run_logged_shell(
        "print -r -- $ZSH_VERSION"
    )

    assert exit_code == 0
    assert displayed.strip()
    assert output_path.read_text().strip()


def test_run_shell_command_inherits_environment_and_path(
    run_logged_shell, custom_command
):
    (exit_code, _, _, _), displayed = run_logged_shell(custom_command)

    assert exit_code == 0
    assert displayed == b"inherited-value\n"


@pytest.mark.parametrize(
    ("chunks", "maximum", "expected", "written"),
    [
        ([], 10, b"", 0),
        ([b""], 0, b"", 0),
        ([b"a", b"b"], 2, b"ab", 2),
        ([b"a", b"b", b"c"], 1, b"a\n[output truncated at 1 bytes]\n", 2),
        ([b"a"], 0, b"\n[output truncated at 0 bytes]\n", 1),
        ([b"\xc3", b"\xa9"], 2, b"\xc3\xa9", 2),
        (
            [b"\xc3\xa9", b"ignored"],
            1,
            b"\xc3\n[output truncated at 1 bytes]\n",
            2,
        ),
        ([b"\xff\x00\r\b\t"], 5, b"\xff\x00\r\b\t", 5),
        ([b"\x1b[31mred", b"\x1b[0m"], 12, b"\x1b[31mred\x1b[0m", 12),
        ([b"\x1b[31mred"], 3, b"\x1b[3\n[output truncated at 3 bytes]\n", 4),
    ],
)
def test_display_budget_preserves_exact_bytes(
    chunks, maximum, expected, written
):
    displayed = []
    actual_written = 0
    for chunk in chunks:
        actual_written = _display_bytes_within_budget(
            displayed.append, chunk, actual_written, maximum
        )
    assert b"".join(displayed) == expected
    assert actual_written == written


def test_user_shell_displays_invalid_utf8_and_ansi_as_original_bytes(tmp_path):
    raw = b"\x1b[31mred\xff\x1b[0m\rNEXT\n"
    command = shlex.join([
        sys.executable,
        "-c",
        f"import os; os.write(1, {raw!r})",
    ])
    displayed = []
    shell_log = io.StringIO()

    exit_code, path, shown, truncated = run_shell_command(
        command,
        shell_log,
        tmp_path,
        cancel=Cancellation(),
        max_output_bytes=10000,
        emit=displayed.append,
    )

    assert exit_code == 0
    assert b"".join(displayed) == raw
    assert path.read_bytes() == raw
    assert path.with_name(f".{path.name}.metadata.json").is_file()
    assert read_output_metadata(path)["output_kind"] == "terminal"
    assert shown == len(raw)
    assert not truncated
    assert shell_log.getvalue() == "\x1b[31mred\ufffd\x1b[0m\rNEXT\n"
