import secrets
import subprocess
from pathlib import Path

from clive.constants import ID_ALPHABET
from clive.constants import ID_LENGTH

DEFAULT_SHELL_TIMEOUT_SECONDS = 120
DEFAULT_MAX_SHELL_OUTPUT_BYTES = 200_000


class ShellExecutor:
    def __init__(
        self,
        root,
        *,
        timeout_seconds,
        max_output_bytes=DEFAULT_MAX_SHELL_OUTPUT_BYTES,
    ):
        self._root = root
        self._timeout_seconds = timeout_seconds
        self._max_output_bytes = max_output_bytes

    def execute(self, key, command):
        if not isinstance(command, str):
            return {
                "key": key,
                "status": "error",
                "reason": "shell needs a string command",
            }
        try:
            completed = subprocess.run(
                ["zsh", "-c", command],
                cwd=self._root,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
                timeout=self._timeout_seconds,
            )
        except subprocess.TimeoutExpired as expired:
            output = expired.stdout or ""
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            output, truncated = self._bounded_output(output)
            return {
                "key": key,
                "status": "timeout",
                "reason": (f"command exceeded {self._timeout_seconds} seconds"),
                "output": output,
                "truncated": truncated,
            }
        output, truncated = self._bounded_output(completed.stdout)
        status = "ok" if completed.returncode == 0 else "failed"
        return {
            "key": key,
            "status": status,
            "exit_code": completed.returncode,
            "output": output,
            "truncated": truncated,
        }

    def _bounded_output(self, output):
        encoded = output.encode("utf-8")
        if len(encoded) <= self._max_output_bytes:
            return output, False
        # A UTF-8 prefix is valid except for a character cut at the end.
        clipped = encoded[: self._max_output_bytes].decode(
            "utf-8", errors="ignore"
        )
        marker = f"\n[output truncated at {self._max_output_bytes} bytes]"
        return f"{clipped}{marker}", True


def run_shell_command(command, shell_log, session_directory):
    while True:
        output_id = "".join(
            secrets.choice(ID_ALPHABET) for _ in range(ID_LENGTH)
        )
        output_path = session_directory / f"{output_id}_output.log"
        try:
            output_log = output_path.open("x", encoding="utf-8")
        except FileExistsError:
            continue
        break
    with output_log:
        with subprocess.Popen(
            ["zsh", "-c", command],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ) as process:
            assert process.stdout is not None
            for output_line in process.stdout:
                print(output_line, end="", flush=True)
                shell_log.write(output_line)
                shell_log.flush()
                output_log.write(output_line)
                output_log.flush()
            return process.wait(), Path(output_log.name)
