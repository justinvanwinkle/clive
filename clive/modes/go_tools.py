import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from pathlib import PurePosixPath

from clive.modes.lsp import LspError
from clive.modes.managed import architecture
from clive.modes.managed import download_verified
from clive.modes.managed import ManagedToolEnvironment
from clive.modes.managed import platform_digest
from clive.modes.managed import platform_directory
from clive.modes.managed import remaining_seconds

_GOPLS_MODULE = "golang.org/x/tools/gopls"
_GO_DIGESTS = {
    ("1.26.6", "darwin", "x64"): (
        "08b65a63f244115121ced6c3b55ad38d801a7442acad5c949a17aad84ae6d684"
    ),
    ("1.26.6", "darwin", "aarch64"): (
        "2dc95ce4675829f2df0e86b28bcef3283635902062a5f0580ca659bf570f3204"
    ),
    ("1.26.6", "linux", "x64"): (
        "708effb774be8237570d0add163225abbdfaf4fca28b2611df167beba4feef89"
    ),
    ("1.26.6", "linux", "aarch64"): (
        "d0507e9e9d7fe012aae570108cbd76c15de879e17130ab8cb90d4d7445cb1f2e"
    ),
}


class GoToolEnvironment(ManagedToolEnvironment):
    def __init__(
        self,
        cache_root,
        go_version,
        gopls_version,
        *,
        install_timeout_seconds,
        build_progress_seconds,
        termination_timeout_seconds,
        lock_poll_seconds,
    ):
        self._go_version = go_version
        self._gopls_version = gopls_version
        self._environment = platform_directory(
            cache_root, "go", f"go-{go_version}-gopls-{gopls_version}"
        )
        self._toolchain = self._environment / "go"
        self._go_executable = self._toolchain / "bin" / "go"
        self._build_progress_seconds = build_progress_seconds
        self._termination_timeout_seconds = termination_timeout_seconds
        super().__init__(
            self._environment / "gopls",
            "Go tooling",
            install_timeout_seconds,
            lock_poll_seconds,
            lock_path=self._environment.with_name(
                f"{self._environment.name}.install.lock"
            ),
        )

    def process_environment(self):
        self.install()
        return _go_environment(self._go_executable)

    def install(self):
        if self._is_ready():
            return
        _require_supported_platform()
        super().install()

    def _is_ready(self):
        return self._go_executable.is_file() and self._executable.is_file()

    def _install(self, deadline):
        asset, digest = _go_asset(self._go_version)
        print("Installing managed Go tooling...", file=sys.stderr, flush=True)
        _install_environment(
            f"https://go.dev/dl/{asset}",
            digest,
            self._gopls_version,
            self._environment,
            remaining_seconds(deadline, "Go tooling"),
            self._build_progress_seconds,
            self._termination_timeout_seconds,
        )
        print("Managed Go tooling installed.", file=sys.stderr, flush=True)


def _require_supported_platform():
    system = platform.system().lower()
    machine = platform.machine().lower()
    if system in {"darwin", "linux"} and architecture(machine) is not None:
        return
    message = (
        f"gopls is unavailable for {system or 'unknown'} {machine or 'unknown'}"
    )
    raise LspError(message)


def _go_asset(version):
    system, machine_architecture, digest = platform_digest(
        _GO_DIGESTS, version, "Go"
    )
    archive_architecture = {"aarch64": "arm64", "x64": "amd64"}[
        machine_architecture
    ]
    return f"go{version}.{system}-{archive_architecture}.tar.gz", digest


def _stage_go(url, expected_digest, staging, timeout):
    archive_path = staging.parent / "go.tar.gz"
    download_verified(
        url, expected_digest, archive_path, timeout, "Go toolchain"
    )
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            members = archive.getmembers()
            if not members or any(
                not _safe_go_member(item) for item in members
            ):
                message = "Go archive contains an unsafe path or link"
                raise LspError(message)
            archive.extractall(staging, members, filter="data")
    except tarfile.TarError as error:
        message = "Go download is not a valid tar archive"
        raise LspError(message) from error
    if not (staging / "go" / "bin" / "go").is_file():
        message = "Go archive does not contain bin/go"
        raise LspError(message)


def _install_environment(
    url,
    expected_digest,
    gopls_version,
    target,
    timeout,
    progress_seconds,
    termination_timeout,
):
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        staging = Path(directory) / "environment"
        staging.mkdir()
        _stage_go(
            url,
            expected_digest,
            staging,
            remaining_seconds(deadline, "Go tooling"),
        )
        _build_gopls(
            staging,
            gopls_version,
            remaining_seconds(deadline, "Go tooling"),
            progress_seconds,
            termination_timeout,
        )
        shutil.rmtree(staging / "build-cache", ignore_errors=True)
        shutil.rmtree(staging / "module-cache", ignore_errors=True)
        if target.exists():
            shutil.rmtree(target)
        os.replace(staging, target)


def _safe_go_member(member):
    path = PurePosixPath(member.name)
    return (
        not path.is_absolute()
        and bool(path.parts)
        and path.parts[0] == "go"
        and ".." not in path.parts
        and not member.issym()
        and not member.islnk()
    )


def _go_environment(go):
    go = Path(go)
    toolchain = go.parent.parent
    path = os.environ.get("PATH", "")
    return {
        **os.environ,
        "PATH": f"{go.parent}{os.pathsep}{path}",
        "GOROOT": str(toolchain),
        "GOTOOLCHAIN": "local",
    }


def _build_gopls(
    staging, version, timeout, progress_seconds, termination_timeout
):
    go = staging / "go" / "bin" / "go"
    log_path = staging.parent / "install.log"
    environment = {
        **_go_environment(go),
        "GOBIN": str(staging),
        "GOCACHE": str(staging / "build-cache"),
        "GOMODCACHE": str(staging / "module-cache"),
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
                    file=sys.stderr,
                    flush=True,
                )
                reported = now
    if process.returncode:
        reason = log_path.read_text().strip() or "go install failed"
        message = f"could not install gopls: {reason}"
        raise LspError(message)
    installed = staging / "gopls"
    if not installed.is_file():
        message = "go install did not produce a gopls executable"
        raise LspError(message)
    installed.chmod(0o755)


def _terminate(process, timeout):
    process.terminate()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=timeout)
