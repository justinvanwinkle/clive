import fcntl
import json
import math
import os
import secrets
from contextlib import contextmanager
from pathlib import Path


def clive_data_path(filename):
    data_home = os.environ.get("XDG_DATA_HOME")
    root = Path(data_home) if data_home else Path.home() / ".local" / "share"
    return root / "clive" / filename


class CredentialFile:
    """Owner-only JSON credentials that subclasses validate on load."""

    filename = None
    label = "provider"

    def __init__(self, path):
        self._path = Path(path)

    @classmethod
    def default(cls):
        return cls(clive_data_path(cls.filename))

    def load(self):
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        credentials = json.loads(text)
        self.validate(credentials)
        return credentials

    def validate(self, credentials):
        raise NotImplementedError

    def save(self, credentials):
        write_private_json(self._path, credentials)

    def delete(self):
        self._path.unlink(missing_ok=True)

    @contextmanager
    def locked(self, deadline, clock, wait, interval):
        self._prepare_directory()
        lock_path = self._path.with_suffix(".lock")
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(descriptor, "r+") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - clock()
                    if remaining <= 0:
                        message = (
                            f"Timed out waiting for {self.label} credentials"
                        )
                        raise TimeoutError(message) from None
                    wait(min(interval, remaining))
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _prepare_directory(self):
        _prepare_private_directory(self._path.parent)


def require_string(value, key, *, label="credential", default=None):
    if not isinstance(value, dict):
        message = f"{label} response must be an object"
        raise ValueError(message)
    item = value.get(key) or default
    if not isinstance(item, str) or not item:
        message = f"{label} response is missing {key}"
        raise ValueError(message)
    return item


def optional_string(value, key, *, label="credential", default=None):
    if not isinstance(value, dict):
        message = f"{label} response must be an object"
        raise ValueError(message)
    item = value.get(key) if default is None else (value.get(key) or default)
    if not isinstance(item, str):
        message = f"{label} {key} must be a string"
        raise ValueError(message)
    return item


def require_number(value, key, *, label="credential", positive=True):
    if not isinstance(value, dict):
        message = f"{label} response must be an object"
        raise ValueError(message)
    item = value.get(key)
    if (
        isinstance(item, bool)
        or not isinstance(item, int | float)
        or not math.isfinite(item)
        or (positive and item <= 0)
    ):
        qualifier = "positive " if positive else ""
        message = f"{label} {key} must be a finite {qualifier}number"
        raise ValueError(message)
    return item


def write_private_json(path, value):
    """Replace path with owner-only JSON; readers never see a partial file."""
    path = Path(path)
    _prepare_private_directory(path.parent)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(value, file)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _prepare_private_directory(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
