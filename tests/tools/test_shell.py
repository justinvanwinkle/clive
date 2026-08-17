import re

from clive.tools.shell import DEFAULT_SHELL_TIMEOUT_SECONDS
from clive.tools.shell import run_shell_command
from clive.tools.shell import ShellExecutor


def test_shell_executor_uses_zsh_and_workspace(tmp_path):
    result = ShellExecutor(
        tmp_path, timeout_seconds=DEFAULT_SHELL_TIMEOUT_SECONDS
    ).execute("shell", "print -r -- $ZSH_VERSION; pwd; exit 7")

    lines = result["output"].splitlines()
    assert result["status"] == "failed"
    assert result["exit_code"] == 7
    assert lines[0]
    assert lines[1] == str(tmp_path)


def test_shell_executor_times_out_with_partial_output(tmp_path):
    executor = ShellExecutor(tmp_path, timeout_seconds=0.2)

    result = executor.execute("shell", "print -r -- early; sleep 5")

    assert result["status"] == "timeout"
    assert "early" in result["output"]


def test_shell_executor_truncates_output(tmp_path):
    executor = ShellExecutor(
        tmp_path,
        timeout_seconds=DEFAULT_SHELL_TIMEOUT_SECONDS,
        max_output_bytes=10,
    )

    result = executor.execute("shell", "printf 123456789012345")

    assert result["truncated"]
    assert "[output truncated at 10 bytes]" in result["output"]


def test_run_shell_command_displays_and_records_merged_output(tmp_path, capsys):
    shell_path = tmp_path / "shell.log"
    with shell_path.open("w") as shell_log:
        exit_code, output_path = run_shell_command(
            "printf 'out\\n'; printf 'err\\n' >&2", shell_log, tmp_path
        )

    assert exit_code == 0
    assert capsys.readouterr().out == "out\nerr\n"
    assert shell_path.read_text() == "out\nerr\n"
    assert output_path.read_text() == "out\nerr\n"
    assert re.fullmatch(
        r"[ABCDEFGHJKMNPRSTUVWXYZ]{8}_output\.log", output_path.name
    )


def test_run_shell_command_uses_zsh(tmp_path, capsys):
    with (tmp_path / "shell.log").open("w") as shell_log:
        exit_code, output_path = run_shell_command(
            "print -r -- $ZSH_VERSION", shell_log, tmp_path
        )

    assert exit_code == 0
    assert capsys.readouterr().out.strip()
    assert output_path.read_text().strip()
