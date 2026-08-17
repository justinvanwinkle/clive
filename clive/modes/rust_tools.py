"""Managed rust-analyzer installation."""

import gzip
import os
import platform
import shutil
import tempfile
import time
from pathlib import Path

from clive.modes.lsp import LspError
from clive.modes.managed import acquire_lock
from clive.modes.managed import architecture
from clive.modes.managed import download_verified
from clive.modes.managed import managed_cache_root
from clive.modes.managed import remaining_seconds

_RUST_ANALYZER_DIGESTS = {
    (
        "2026-08-17.4",
        "darwin",
        "aarch64",
    ): "ece932daf2f077be87bf745d2eb0a62cbc550f4b1e2e31ca76dfafdd0cc599b3",
    (
        "2026-08-17.4",
        "darwin",
        "x64",
    ): "134a7d305991de776864e43d1e6c291f60fa2888d4b9b7749864c562c5dc28b7",
    (
        "2026-08-17.4",
        "linux",
        "aarch64",
    ): "941ad31c4256eec3c8457257b0fcfb696d2b4f80c0e5a996f7375a92130c2447",
    (
        "2026-08-17.4",
        "linux",
        "x64",
    ): "a559eaa29920e4c12718fba101f2055f1da0ad8bc458ef9dc1a670778cc66901",
}


class RustAnalyzerEnvironment:
    def __init__(self, cache_root, version, *, install_timeout_seconds):
        self._version = version
        system = platform.system().lower() or "unknown"
        machine_architecture = architecture(platform.machine()) or "unknown"
        environment = (
            Path(cache_root)
            / "clive"
            / "rust"
            / f"rust-analyzer-{version}-{system}-{machine_architecture}"
        )
        self._executable = environment / "rust-analyzer"
        self._lock_path = environment / "install.lock"
        self._install_timeout_seconds = install_timeout_seconds

    def command(self):
        self._ensure()
        return [str(self._executable)]

    def _ensure(self):
        if self._executable.is_file():
            return
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self._install_timeout_seconds
        with self._lock_path.open("a+b") as lock:
            acquire_lock(lock, deadline, "rust-analyzer")
            if self._executable.is_file():
                return
            print("Installing managed rust-analyzer...", flush=True)
            asset, digest = _rust_analyzer_asset(self._version)
            url = (
                "https://github.com/rust-lang/rust-analyzer/releases/download/"
                f"{self._version}/{asset}"
            )
            _install_rust_analyzer(
                url,
                digest,
                self._executable,
                remaining_seconds(deadline, "rust-analyzer"),
            )
            print("Managed rust-analyzer installed.", flush=True)


def rust_cache_root():
    return managed_cache_root()


def _rust_analyzer_asset(version):
    system = platform.system().lower()
    machine = platform.machine().lower()
    machine_architecture = architecture(machine)
    digest = _RUST_ANALYZER_DIGESTS.get((version, system, machine_architecture))
    if digest is None:
        message = (
            f"rust-analyzer {version} is unavailable for "
            f"{system or 'unknown'} {machine or 'unknown'}"
        )
        raise LspError(message)
    triples = {
        ("darwin", "aarch64"): "aarch64-apple-darwin",
        ("darwin", "x64"): "x86_64-apple-darwin",
        ("linux", "aarch64"): "aarch64-unknown-linux-gnu",
        ("linux", "x64"): "x86_64-unknown-linux-gnu",
    }
    asset = f"rust-analyzer-{triples[system, machine_architecture]}.gz"
    return asset, digest


def _install_rust_analyzer(url, expected_digest, target, timeout):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        archive_path = Path(directory) / "rust-analyzer.gz"
        installed = Path(directory) / "rust-analyzer"
        download_verified(
            url, expected_digest, archive_path, timeout, "rust-analyzer"
        )
        try:
            with gzip.open(archive_path, "rb") as archive:
                with installed.open("wb") as executable:
                    shutil.copyfileobj(archive, executable)
        except gzip.BadGzipFile as error:
            message = "rust-analyzer download is not a valid gzip archive"
            raise LspError(message) from error
        installed.chmod(0o755)
        os.replace(installed, target)
