import shutil
import subprocess

import pytest


@pytest.mark.parametrize(
    "command",
    [
        ["uv", "run", "ruff", "check", "."],
        ["uv", "run", "ruff", "format", "--check", "."],
        ["uv", "run", "ty", "check", "clive"],
        ["dead_code.py", "clive"],
    ],
    ids=["ruff-check", "ruff-format", "ty-check", "dead-code"],
)
def test_code_quality(command):
    binary = command[0]
    if not shutil.which(binary):
        pytest.skip(f"{binary} not found in PATH")
    result = subprocess.run(
        command, capture_output=True, text=True, check=False
    )
    cmd_str = " ".join(command)
    assert result.returncode == 0, (
        f"Command {cmd_str} failed with exit code {result.returncode}:\n"
        f"STDOUT:\n{result.stdout}\n"
        f"STDERR:\n{result.stderr}"
    )
