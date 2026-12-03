import io
import json
import os
import platform
import tempfile
from pathlib import Path
from types import MappingProxyType

from clive.constants import OUTPUT_KIND_TEXT
from clive.modes.lsp import LspError
from clive.modes.managed import architecture
from clive.modes.managed import download_verified
from clive.modes.managed import ManagedToolEnvironment
from clive.modes.managed import platform_directory
from clive.modes.managed import remaining_seconds
from clive.output_artifacts import capture_output
from clive.output_artifacts import existing_output_path
from clive.output_artifacts import new_output_path
from clive.output_artifacts import stream_text_output
from clive.tools.process import record_process
from clive.tools.tool import displayed_command
from clive.tools.tool import resolve_cwd
from clive.tools.tool import safe_display_text

_JAQ_ASSETS = MappingProxyType({
    ("3.1.1", "darwin", "aarch64"): (
        "jaq-aarch64-apple-darwin",
        "b1a2e63384e156d90bbf61a1142302aa59bfebd8c89e24dfc9b5747618880fcd",
    ),
    ("3.1.1", "darwin", "x64"): (
        "jaq-x86_64-apple-darwin",
        "34b1a9495dbd28df09ad83c832a2ae4be60657d8c24e72f28565cd19b98ed0af",
    ),
    ("3.1.1", "linux", "aarch64"): (
        "jaq-aarch64-unknown-linux-gnu",
        "bdda42d5a8c060a2c7916b287a227e7750d5fccbd4c37aacf0ab863010921829",
    ),
    ("3.1.1", "linux", "x64"): (
        "jaq-x86_64-unknown-linux-gnu",
        "5922c7b67d9bd6841d6676d1f954410c6bf04b47203dcb661c4f052dfef7f454",
    ),
})


class JaqError(RuntimeError):
    pass


class JaqEnvironment(ManagedToolEnvironment):
    def __init__(
        self, cache_root, version, *, install_timeout_seconds, lock_poll_seconds
    ):
        self._version = version
        environment = platform_directory(cache_root, "jaq", f"jaq-{version}")
        super().__init__(
            environment / "jaq",
            "jaq",
            install_timeout_seconds,
            lock_poll_seconds,
        )

    def _install(self, deadline):
        print("Installing managed jaq...", flush=True)
        asset, digest = _jaq_asset(self._version)
        url = (
            "https://github.com/01mf02/jaq/releases/download/"
            f"v{self._version}/{asset}"
        )
        _install_jaq(
            url, digest, self._executable, remaining_seconds(deadline, "jaq")
        )
        print("Managed jaq installed.", flush=True)


def query_command(executable, expression, path):
    return [
        *executable,
        "--compact-output",
        "--monochrome-output",
        "--",
        expression,
        path,
    ]


class JsonQueryExecutor:
    def __init__(self, root, output_directory, command, *, timeout_seconds):
        self._root = root
        self._output_directory = output_directory
        self._command = command
        self._timeout_seconds = timeout_seconds

    def execute(self, filter_text, path, cancel, *, cwd=None):
        root = resolve_cwd(self._root, cwd)
        try:
            command = query_command(self._command(), filter_text, path)
        except (JaqError, LspError, OSError) as error:
            return {"status": "error", "reason": str(error)}
        output_path = new_output_path(self._output_directory)
        try:
            with stream_text_output(output_path):
                result = self._run(command, output_path, cancel, root)
            return result
        except (OSError, ValueError) as error:
            return {
                "status": "error",
                "command": displayed_command(command),
                "reason": str(error),
                "output_path": str(output_path),
            }

    def diagnostic(self, output_path):
        return query_diagnostic(self._output_directory, output_path)

    def _run(self, command, output_path, cancel, root):
        expression = displayed_command(command)
        outcome, _, _ = record_process(
            command,
            root,
            output_path,
            timeout_seconds=self._timeout_seconds,
            cancel=cancel,
        )
        recorded = {"output_path": str(output_path), "cwd": str(root)}
        if outcome.timed_out:
            return {
                "status": "timeout",
                "command": expression,
                "reason": (f"query exceeded {self._timeout_seconds} seconds"),
                **recorded,
            }
        if cancel.is_cancelled:
            return {"status": "interrupted", "command": expression, **recorded}
        status = "ok" if outcome.exit_code == 0 else "failed"
        return {
            "status": status,
            "command": expression,
            "exit_code": outcome.exit_code,
            **recorded,
        }


def query_diagnostic(session_directory, output_path):
    """Extract a sanitized first stderr line from an owned query artifact."""
    if (
        session_directory is None
        or not isinstance(output_path, str)
        or not output_path
    ):
        return None
    try:
        session_dir = Path(session_directory).resolve()
        candidate = Path(output_path)
        requested = session_dir / candidate
        if requested.is_symlink():
            return None
        path = existing_output_path(session_dir, requested.resolve())
        if path is None:
            return None
        capture = capture_output(
            path, kinds=(OUTPUT_KIND_TEXT,), tail=io.DEFAULT_BUFFER_SIZE
        )
        if capture.changed or capture.data is None:
            return None
        data = capture.data
    except OSError, ValueError:
        return None

    marker = b"\n[stderr]\n"
    if marker in data:
        stderr_bytes = data.rsplit(marker, 1)[1]
    elif data.startswith(b"[stderr]\n"):
        stderr_bytes = data[len(b"[stderr]\n") :]
    else:
        return None

    try:
        stderr_text = stderr_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    first_line = None
    for line in stderr_text.splitlines():
        stripped = line.strip()
        if stripped:
            first_line = stripped
            break
    if not first_line:
        return None

    if first_line.startswith(("{", "[")):
        return None
    try:
        parsed = json.loads(first_line)
        if isinstance(parsed, (dict, list)):
            return None
    except ValueError, RecursionError:
        pass

    sanitized = safe_display_text(first_line)
    if not sanitized or sanitized == "details omitted":
        return None
    if "data:" in sanitized.lower() or sanitized.startswith(("{", "[")):
        return None
    return sanitized


def _jaq_asset(version):
    system = platform.system().lower() or "unknown"
    machine_architecture = architecture(platform.machine()) or "unknown"
    asset = _JAQ_ASSETS.get((version, system, machine_architecture))
    if asset is None:
        message = (
            f"jaq {version} is unsupported on {system}/{machine_architecture}"
        )
        raise JaqError(message)
    return asset


def _install_jaq(url, expected_digest, target, timeout):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        installed = Path(directory) / "jaq"
        download_verified(url, expected_digest, installed, timeout, "jaq")
        installed.chmod(0o755)
        os.replace(installed, target)
