"""Managed gopls installation."""

import os
import platform
import shutil
import subprocess
import tempfile
import time
from contextlib import suppress
from pathlib import Path

from clive.modes.lsp import LspError
from clive.modes.managed import acquire_lock
from clive.modes.managed import architecture
from clive.modes.managed import managed_cache_root
from clive.modes.managed import remaining_seconds

_GOPLS_MODULE = "golang.org/x/tools/gopls"


class GoToolEnvironment:
    def __init__(
        self,
        cache_root,
        version,
        *,
        install_timeout_seconds,
        build_progress_seconds,
        termination_timeout_seconds,
    ):
        self._version = version
        system = platform.system().lower() or "unknown"
        machine_architecture = architecture(platform.machine()) or "unknown"
        environment = (
            Path(cache_root)
            / "clive"
            / "go"
            / f"gopls-{version}-{system}-{machine_architecture}"
        )
        self._executable = environment / "gopls"
        self._lock_path = environment / "install.lock"
        self._install_timeout_seconds = install_timeout_seconds
        self._build_progress_seconds = build_progress_seconds
        self._termination_timeout_seconds = termination_timeout_seconds

    def command(self):
        self._ensure()
        return [str(self._executable)]

    def _ensure(self):
        if self._executable.is_file():
            return
        _require_supported_platform()
        go = shutil.which("go")
        if go is None:
            message = "Go toolchain is required to install managed gopls"
            raise LspError(message)
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self._install_timeout_seconds
        with self._lock_path.open("a+b") as lock:
            acquire_lock(lock, deadline, "gopls")
            if self._executable.is_file():
                return
            print("Installing managed gopls...", flush=True)
            _install_gopls(
                Path(go),
                self._executable,
                self._version,
                remaining_seconds(deadline, "gopls"),
                self._build_progress_seconds,
                self._termination_timeout_seconds,
            )
            print("Managed gopls installed.", flush=True)


def go_cache_root():
    return managed_cache_root()


def _require_supported_platform():
    system = platform.system().lower()
    machine = platform.machine().lower()
    if system in {"darwin", "linux"} and architecture(machine) is not None:
        return
    message = (
        f"gopls is unavailable for {system or 'unknown'} {machine or 'unknown'}"
    )
    raise LspError(message)


def _install_gopls(
    go, target, version, timeout, progress_seconds, termination_timeout
):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        directory = Path(directory)
        staging = directory / "bin"
        staging.mkdir()
        log_path = directory / "install.log"
        environment = {
            **os.environ,
            "GOBIN": str(staging),
            "GOCACHE": str(target.parent / "build-cache"),
            "GOMODCACHE": str(target.parent / "module-cache"),
            "GOWORK": "off",
        }
        started = time.monotonic()
        deadline = started + timeout
        with log_path.open("w+b") as output:
            process = subprocess.Popen(
                [str(go), "install", f"{_GOPLS_MODULE}@v{version}"],
                env=environment,
                stdout=output,
                stderr=subprocess.STDOUT,
            )
            reported = started
            while process.poll() is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _terminate(process, termination_timeout)
                    message = f"gopls install exceeded {timeout} seconds"
                    raise LspError(message)
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=min(1, remaining))
                now = time.monotonic()
                if now - reported >= progress_seconds:
                    print(
                        f"Building gopls for {int(now - started)}s...",
                        flush=True,
                    )
                    reported = now
        if process.returncode:
            reason = log_path.read_text().strip()
            failure = reason or "go install failed"
            message = f"could not install gopls: {failure}"
            raise LspError(message)
        installed = staging / "gopls"
        if not installed.is_file():
            message = "go install did not produce a gopls executable"
            raise LspError(message)
        installed.chmod(0o755)
        os.replace(installed, target)


def _terminate(process, timeout):
    process.terminate()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
