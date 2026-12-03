import fcntl
import hashlib
import logging
import platform
import time
from abc import ABC
from abc import abstractmethod
from pathlib import Path

from clive.modes.lsp import LspError
from clive.providers.http import external_http_response

log = logging.getLogger(__name__)


class ManagedToolEnvironment(ABC):
    def __init__(
        self,
        executable,
        name,
        install_timeout_seconds,
        lock_poll_seconds,
        *,
        lock_path=None,
    ):
        self._executable = Path(executable)
        self._name = name
        self._lock_path = lock_path or self._executable.parent / "install.lock"
        self._install_timeout_seconds = install_timeout_seconds
        self._lock_poll_seconds = lock_poll_seconds

    def command(self):
        self.install()
        return [str(self._executable)]

    def install(self):
        if self._is_ready():
            return
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self._install_timeout_seconds
        with self._lock_path.open("a+b") as lock:
            acquire_lock(lock, deadline, self._name, self._lock_poll_seconds)
            if not self._is_ready():
                self._install(deadline)

    def _is_ready(self):
        return self._executable.is_file()

    @abstractmethod
    def _install(self, deadline):
        """Publish the installation under its lock and shared deadline."""
        raise NotImplementedError


def architecture(machine):
    return {
        "aarch64": "aarch64",
        "arm64": "aarch64",
        "amd64": "x64",
        "x86_64": "x64",
    }.get(machine.lower())


def platform_directory(cache_root, family, stem):
    """Where one version of a managed tool installs for this platform."""
    system = platform.system().lower() or "unknown"
    machine_architecture = architecture(platform.machine()) or "unknown"
    name = f"{stem}-{system}-{machine_architecture}"
    return Path(cache_root) / "clive" / family / name


def platform_digest(digests, version, name):
    """Return this platform's system, architecture, and pinned digest."""
    system = platform.system().lower()
    machine = platform.machine().lower()
    machine_architecture = architecture(machine)
    digest = digests.get((version, system, machine_architecture))
    if digest is None:
        message = (
            f"{name} {version} is unavailable for "
            f"{system or 'unknown'} {machine or 'unknown'}"
        )
        raise LspError(message)
    return system, machine_architecture, digest


def download_verified(url, expected_digest, target, timeout, name):
    log.info("managed download starting name=%s url=%s", name, url)
    digest = hashlib.sha256()
    started = time.monotonic()
    deadline = started + timeout
    reported = started
    downloaded = 0
    with (
        external_http_response(url, timeout=timeout) as response,
        target.open("wb") as output,
    ):
        while chunk := response.read(1024 * 1024):
            output.write(chunk)
            digest.update(chunk)
            downloaded += len(chunk)
            now = time.monotonic()
            if now >= deadline:
                message = f"{name} download exceeded {timeout} seconds"
                raise LspError(message)
            if now - reported >= 5:
                elapsed = int(now - started)
                print(
                    f"Downloaded {downloaded // 1_048_576} MiB of {name} "
                    f"in {elapsed}s...",
                    flush=True,
                )
                reported = now
    actual_digest = digest.hexdigest()
    if actual_digest != expected_digest:
        message = (
            f"{name} download checksum mismatch: expected {expected_digest}, "
            f"got {actual_digest}"
        )
        raise LspError(message)
    log.info(
        "managed download finished name=%s bytes=%d elapsed_ms=%d",
        name,
        downloaded,
        int((time.monotonic() - started) * 1000),
    )


def acquire_lock(lock, deadline, name, poll_seconds):
    log.debug("managed installation lock waiting name=%s", name)
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            log.debug("managed installation lock acquired name=%s", name)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                message = f"timed out waiting for {name} installation"
                raise LspError(message) from None
            time.sleep(poll_seconds)


def remaining_seconds(deadline, name):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        message = f"{name} installation timed out"
        raise LspError(message)
    return remaining
