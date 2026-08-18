import re
import sys
from pathlib import Path

from clive.tools.shell import DEFAULT_SHELL_TIMEOUT_SECONDS
from clive.tools.shell import run_shell_command
from clive.tools.shell import ShellExecutor

OUTPUT_NAME = r"[ABCDEFGHJKMNPRSTUVWXYZ]{8}_output\.log"


def make_executor(tmp_path, **options):
    options.setdefault("timeout_seconds", DEFAULT_SHELL_TIMEOUT_SECONDS)
    return ShellExecutor(tmp_path, tmp_path, **options)


def test_shell_executor_runs_argument_list_in_workspace(tmp_path):
    result = make_executor(tmp_path).execute(
        "shell",
        [
            sys.executable,
            "-c",
            "import os; print(os.getcwd()); raise SystemExit(7)",
        ],
    )

    lines = result["output"].splitlines()
    assert result["status"] == "failed"
    assert result["exit_code"] == 7
    assert lines == [str(tmp_path)]


def test_shell_executor_gives_stdout_and_stderr_a_terminal(tmp_path):
    result = make_executor(tmp_path).execute(
        "shell",
        [
            sys.executable,
            "-c",
            "import os; print(os.isatty(1), os.isatty(2))",
        ],
    )

    assert result["output"] == "True True\n"


def test_shell_executor_disables_interactive_paging(tmp_path):
    result = make_executor(tmp_path).execute(
        "shell",
        [
            sys.executable,
            "-c",
            "import os; print(os.environ['PAGER'])",
        ],
    )

    assert result["output"] == "cat\n"


def test_shell_executor_consumes_unanswerable_terminal_queries(tmp_path):
    result = make_executor(tmp_path).execute(
        "shell",
        [
            sys.executable,
            "-c",
            (
                "import os; "
                "os.write(1, b'before\\x1b]10;?\\x07\\x1b[cafter')"
            ),
        ],
    )

    assert result["output"] == "beforeafter"


def test_shell_executor_times_out_with_partial_output(tmp_path):
    executor = make_executor(tmp_path, timeout_seconds=0.2)

    result = executor.execute(
        "shell", ["zsh", "-c", "print -r -- early; sleep 5"]
    )

    assert result["status"] == "timeout"
    assert "early" in result["output"]
    assert "early" in Path(result["output_path"]).read_text()


def test_shell_executor_tees_whole_output_and_reports_the_bound(tmp_path):
    """Truncation bounds what the model reads; the file keeps it all."""
    executor = make_executor(tmp_path, max_output_bytes=10)

    result = executor.execute("shell", ["printf", "123456789012345"])

    assert result["truncated"]
    assert result["displayed_bytes"] == 10
    assert result["max_output_bytes"] == 10
    assert "[output truncated at 10 bytes]" in result["output"]
    assert Path(result["output_path"]).read_text() == "123456789012345"
    assert Path(result["output_path"]).parent.name == "command_outputs"
    assert re.fullmatch(OUTPUT_NAME, Path(result["output_path"]).name)


def test_run_shell_command_displays_and_records_merged_output(tmp_path):
    shell_path = tmp_path / "shell.log"
    displayed = []
    with shell_path.open("w") as shell_log:
        exit_code, output_path, shown, truncated = run_shell_command(
            "printf 'out\\n'; printf 'err\\n' >&2",
            shell_log,
            tmp_path,
            emit=displayed.append,
        )

    assert exit_code == 0
    assert not truncated
    assert shown == len("out\nerr\n")
    assert "".join(displayed) == "out\nerr\n"
    assert shell_path.read_text() == "out\nerr\n"
    assert output_path.read_text() == "out\nerr\n"
    assert output_path.parent == tmp_path / "command_outputs"
    assert re.fullmatch(OUTPUT_NAME, output_path.name)


def test_run_shell_command_bounds_display_but_not_the_file(tmp_path):
    displayed = []
    with (tmp_path / "shell.log").open("w") as shell_log:
        _, output_path, shown, truncated = run_shell_command(
            "printf '123456789012345'",
            shell_log,
            tmp_path,
            max_output_bytes=10,
            emit=displayed.append,
        )

    assert truncated
    assert shown == 10
    assert "".join(displayed) == "1234567890\n[output truncated at 10 bytes]\n"
    assert output_path.read_text() == "123456789012345"


def test_run_shell_command_uses_zsh(tmp_path):
    displayed = []
    with (tmp_path / "shell.log").open("w") as shell_log:
        exit_code, output_path, _, _ = run_shell_command(
            "print -r -- $ZSH_VERSION",
            shell_log,
            tmp_path,
            emit=displayed.append,
        )

    assert exit_code == 0
    assert "".join(displayed).strip()
    assert output_path.read_text().strip()
