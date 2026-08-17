"""Managed Bun and npm packages used by the TypeScript mode."""

import fcntl
import hashlib
import json
import os
import platform
import shutil
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.request import urlopen

from clive.modes.lsp import LspError

TYPESCRIPT_LANGUAGE_SERVER_VERSION = "5.3.0"
TYPESCRIPT_VERSION = "5.9.3"

_BUN_DIGESTS = {
    ("1.3.14", "darwin", "aarch64"): (
        "d8b96221828ad6f97ac7ac0ab7e95872341af763001e8803e8267652c2652620"
    ),
    ("1.3.14", "darwin", "x64"): (
        "4183df3374623e5bab315c547cfa0974533cd457d86b73b639f7a87974cd6633"
    ),
    ("1.3.14", "linux", "aarch64"): (
        "a27ffb63a8310375836e0d6f668ae17fa8d8d18b88c37c821c65331973a19a3b"
    ),
    ("1.3.14", "linux", "x64"): (
        "951ee2aee855f08595aeec6225226a298d3fea83a3dcd6465c09cbccdf7e848f"
    ),
}

_PACKAGE_DOCUMENT = {
    "dependencies": {
        "typescript": TYPESCRIPT_VERSION,
        "typescript-language-server": TYPESCRIPT_LANGUAGE_SERVER_VERSION,
    }
}

_BUN_LOCK_DOCUMENT = {
    "lockfileVersion": 1,
    "configVersion": 1,
    "workspaces": {"": {"dependencies": _PACKAGE_DOCUMENT["dependencies"]}},
    "packages": {
        "typescript": [
            "typescript@5.9.3",
            "",
            {"bin": {"tsc": "bin/tsc", "tsserver": "bin/tsserver"}},
            (
                "sha512-jl1vZzPDinLr9eUt3J/t7V6FgNEw9QjvBPdysz9KfQDD41fQrC2Y4v"
                "KQdiaUpFT4bXlb1RHhLpp8wtm6M5TgSw=="
            ),
        ],
        "typescript-language-server": [
            "typescript-language-server@5.3.0",
            "",
            {"bin": {"typescript-language-server": "lib/cli.mjs"}},
            (
                "sha512-5puofxZHgFdAYtfNpmwCAvgtaYgg8wrUnH30m7Ze3QuguId5RNRadKASp"
                "OpyDxTyUdAF51FjhTdjntLw/EuWcQ=="
            ),
        ],
    },
}
_BUN_LOCK = json.dumps(_BUN_LOCK_DOCUMENT, indent=2) + "\n"


class TypeScriptToolEnvironment:
    def __init__(self, cache_root, bun_version, *, install_timeout_seconds):
        self._bun_version = bun_version
        platform_name = platform.system().lower() or "unknown"
        architecture = _architecture(platform.machine()) or "unknown"
        environment = (
            Path(cache_root)
            / "clive"
            / "typescript"
            / f"bun-{bun_version}-{platform_name}-{architecture}"
        )
        self._bun_path = environment / "bun"
        self._tools_path = environment / (
            f"tsls-{TYPESCRIPT_LANGUAGE_SERVER_VERSION}-"
            f"typescript-{TYPESCRIPT_VERSION}"
        )
        self._lock_path = environment / "install.lock"
        self._install_timeout_seconds = install_timeout_seconds

    @property
    def tsserver_path(self):
        return (
            self._tools_path
            / "node_modules"
            / "typescript"
            / "lib"
            / "tsserver.js"
        )

    def command(self):
        self._ensure()
        server = (
            self._tools_path
            / "node_modules"
            / "typescript-language-server"
            / "lib"
            / "cli.mjs"
        )
        return [str(self._bun_path), str(server), "--stdio"]

    def _ensure(self):
        if self._is_ready():
            return
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self._install_timeout_seconds
        with self._lock_path.open("a+b") as lock:
            _acquire_lock(lock, deadline)
            if self._is_ready():
                return
            print("Installing managed TypeScript tooling...", flush=True)
            if not self._bun_path.is_file():
                _, _, asset, digest = _bun_asset(self._bun_version)
                url = (
                    "https://github.com/oven-sh/bun/releases/download/"
                    f"bun-v{self._bun_version}/{asset}"
                )
                _install_bun(
                    url, digest, self._bun_path, _remaining_seconds(deadline)
                )
            _install_typescript_tools(
                self._bun_path, self._tools_path, _remaining_seconds(deadline)
            )
            print("Managed TypeScript tooling installed.", flush=True)

    def _is_ready(self):
        server = (
            self._tools_path
            / "node_modules"
            / "typescript-language-server"
            / "lib"
            / "cli.mjs"
        )
        return (
            self._bun_path.is_file()
            and server.is_file()
            and self.tsserver_path.is_file()
        )


def typescript_cache_root():
    configured = os.environ.get("XDG_CACHE_HOME")
    if configured and Path(configured).is_absolute():
        return Path(configured)
    return Path.home() / ".cache"


def _bun_asset(version):
    system = platform.system().lower()
    machine = platform.machine().lower()
    architecture = _architecture(machine)
    key = (version, system, architecture)
    digest = _BUN_DIGESTS.get(key)
    if digest is None:
        message = (
            f"Bun {version} is unavailable for {system or 'unknown'} "
            f"{machine or 'unknown'}"
        )
        raise LspError(message)
    asset = f"bun-{system}-{architecture}.zip"
    return system, architecture, asset, digest


def _architecture(machine):
    return {
        "aarch64": "aarch64",
        "arm64": "aarch64",
        "amd64": "x64",
        "x86_64": "x64",
    }.get(machine.lower())


def _install_bun(url, expected_digest, target, timeout):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        archive_path = Path(directory) / "bun.zip"
        digest = hashlib.sha256()
        started = time.monotonic()
        deadline = started + timeout
        reported = started
        downloaded = 0
        with (
            urlopen(url, timeout=timeout) as response,  # noqa: S310
            archive_path.open("wb") as archive,
        ):
            while chunk := response.read(1024 * 1024):
                archive.write(chunk)
                digest.update(chunk)
                downloaded += len(chunk)
                now = time.monotonic()
                if now >= deadline:
                    message = f"Bun download exceeded {timeout} seconds"
                    raise LspError(message)
                if now - reported >= 5:
                    elapsed = int(now - started)
                    print(
                        f"Downloaded {downloaded // 1_048_576} MiB of Bun "
                        f"in {elapsed}s...",
                        flush=True,
                    )
                    reported = now
        actual_digest = digest.hexdigest()
        if actual_digest != expected_digest:
            message = (
                f"Bun download checksum mismatch: expected {expected_digest}, "
                f"got {actual_digest}"
            )
            raise LspError(message)
        with zipfile.ZipFile(archive_path) as archive:
            members = [
                name for name in archive.namelist() if name.endswith("/bun")
            ]
            if len(members) != 1:
                message = "Bun archive does not contain exactly one executable"
                raise LspError(message)
            installed = Path(directory) / "bun"
            installed.write_bytes(archive.read(members[0]))
        installed.chmod(0o755)
        os.replace(installed, target)


def _install_typescript_tools(bun_path, target, timeout):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        staging = Path(directory) / "tools"
        staging.mkdir()
        package_text = json.dumps(_PACKAGE_DOCUMENT, indent=2) + "\n"
        (staging / "package.json").write_text(package_text)
        (staging / "bun.lock").write_text(_BUN_LOCK)
        try:
            completed = subprocess.run(
                [
                    str(bun_path),
                    "install",
                    "--frozen-lockfile",
                    "--ignore-scripts",
                ],
                cwd=staging,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as error:
            message = f"TypeScript tooling install exceeded {timeout} seconds"
            raise LspError(message) from error
        if completed.returncode:
            reason = completed.stderr.strip() or completed.stdout.strip()
            message = f"could not install TypeScript tooling: {reason}"
            raise LspError(message)
        if target.exists():
            shutil.rmtree(target)
        os.replace(staging, target)


def _acquire_lock(lock, deadline):
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                message = (
                    "timed out waiting for TypeScript tooling installation"
                )
                raise LspError(message) from None
            time.sleep(0.05)


def _remaining_seconds(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        message = "TypeScript tooling installation timed out"
        raise LspError(message)
    return remaining
