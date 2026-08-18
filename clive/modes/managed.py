"""Shared acquisition mechanics for managed language-server executables."""

import fcntl
import hashlib
import logging
import os
import time
from pathlib import Path
from urllib.request import urlopen

from clive.modes.lsp import LspError

log = logging.getLogger(__name__)


def managed_cache_root():
    configured = os.environ.get("XDG_CACHE_HOME")
    if configured and Path(configured).is_absolute():
        return Path(configured)
    return Path.home() / ".cache"


def architecture(machine):
    return {
        "aarch64": "aarch64",
        "arm64": "aarch64",
        "amd64": "x64",
        "x86_64": "x64",
    }.get(machine.lower())


def download_verified(url, expected_digest, target, timeout, name):
    log.info("managed download starting name=%s url=%s", name, url)
    digest = hashlib.sha256()
    started = time.monotonic()
    deadline = started + timeout
    reported = started
    downloaded = 0
    with (
        urlopen(url, timeout=timeout) as response,  # noqa: S310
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


def acquire_lock(lock, deadline, name):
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
            time.sleep(0.05)


def remaining_seconds(deadline, name):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        message = f"{name} installation timed out"
        raise LspError(message)
    return remaining
