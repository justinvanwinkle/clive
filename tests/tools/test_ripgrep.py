import sys

import pytest

from clive.providers.http import Cancellation
from clive.tools.ripgrep import FileSelection
from clive.tools.ripgrep import RipgrepExecutor


def executor(tmp_path):
    return RipgrepExecutor(
        tmp_path, lambda: ["rg"], timeout_seconds=5, max_output_bytes=100000
    )


def test_glob_matching_nothing_is_an_empty_success(tmp_path):
    (tmp_path / "notes.txt").write_text("notes\n")

    result = executor(tmp_path).glob("**/*.py", Cancellation())

    assert result["status"] == "ok"
    assert result["paths"] == []
    assert "exit_code" not in result
    assert result["command"] == ("rg --files --null --glob '**/*.py' .")


def test_search_matching_nothing_is_an_empty_success(tmp_path):
    (tmp_path / "notes.txt").write_text("notes\n")

    result = executor(tmp_path).search("needle", Cancellation())

    assert result["status"] == "ok"
    assert result["matches"] == []


def test_failed_run_reports_the_command_it_ran(tmp_path):
    result = executor(tmp_path).search(
        "needle", Cancellation(), selection=FileSelection(include=("[",))
    )

    assert result["status"] == "failed"
    assert result["exit_code"] == 2
    assert "unclosed character class" in result["stderr"]
    assert result["command"] == (
        "rg --glob '[' --json --line-number --column --color never -- needle ."
    )


def test_failed_search_preserves_matches_produced_before_error(tmp_path):
    command = tmp_path / "partial-rg"
    command.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "print(json.dumps({\n"
        "    'type': 'match',\n"
        "    'data': {\n"
        "        'path': {'text': './readable.txt'},\n"
        "        'lines': {'text': 'needle here\\n'},\n"
        "        'line_number': 3,\n"
        "        'submatches': [{\n"
        "            'start': 0, 'end': 6, 'match': {'text': 'needle'}\n"
        "        }],\n"
        "    },\n"
        "}))\n"
        "print('another file is unreadable', file=sys.stderr)\n"
        "raise SystemExit(2)\n"
    )
    command.chmod(0o755)
    partial_executor = RipgrepExecutor(
        tmp_path,
        lambda: [str(command)],
        timeout_seconds=5,
        max_output_bytes=100000,
    )

    result = partial_executor.search("needle", Cancellation())

    assert result["status"] == "failed"
    assert result["exit_code"] == 2
    assert result["matches"] == [
        {
            "path": "readable.txt",
            "line": 3,
            "column": 1,
            "text": "needle here",
            "submatches": [{"start": 0, "end": 6, "text": "needle"}],
        }
    ]
    assert "another file is unreadable" in result["stderr"]


@pytest.mark.parametrize("cancelled", [False, True])
def test_run_reports_timeout_or_prior_cancellation(tmp_path, cancelled):
    cancel = Cancellation()
    if cancelled:
        cancel.cancel()
    runner = RipgrepExecutor(
        tmp_path,
        lambda: [sys.executable, "-c", "import time; time.sleep(60)"],
        timeout_seconds=0.05,
        max_output_bytes=1000,
    )

    result = runner.glob(None, cancel=cancel)

    assert result["status"] == ("interrupted" if cancelled else "timeout")


def test_run_rejects_output_above_limit(tmp_path):
    runner = RipgrepExecutor(
        tmp_path,
        lambda: [sys.executable, "-c", "print('x' * 20)"],
        timeout_seconds=1,
        max_output_bytes=20,
    )

    result = runner.glob(None, Cancellation())

    assert result["status"] == "error"
    assert result["reason"] == "ripgrep output exceeded 20 bytes"
