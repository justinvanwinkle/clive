import fcntl
import json
import os
from pathlib import Path

from clive.constants import DIRECTORY_LEASE_DIRECTORY
from clive.constants import DIRECTORY_LEASE_LOCK_FILENAME
from clive.constants import SUBAGENT_DIRECTORY
from clive.ids import random_id


def _is_absolute_path(value):
    return isinstance(value, str) and Path(value).is_absolute()


def read_directory_state(path):
    state = json.loads(Path(path).read_text(encoding="utf-8"))
    if (
        not isinstance(state, dict)
        or not _is_absolute_path(state.get("base"))
        or not isinstance(state.get("stack"), list)
        or not all(_is_absolute_path(value) for value in state["stack"])
    ):
        message = f"invalid saved directory state: {path}"
        raise ValueError(message)
    return state


def _saved_directory(path):
    state = read_directory_state(path)
    selected = state["stack"][-1] if state["stack"] else state["base"]
    return Path(selected).resolve()


def session_root(directory):
    root = Path(directory).resolve()
    while root.parent.name == SUBAGENT_DIRECTORY:
        root = root.parent.parent
    return root


class DirectoryLease:
    """Protect a captured call cwd or a running child's current directory."""

    def __init__(self, directory, cwd, *, state_path=None):
        root = session_root(directory)
        selected = Path(cwd).resolve()
        with DirectoryAdmission(root):
            leases = root / DIRECTORY_LEASE_DIRECTORY
            leases.mkdir(parents=True, exist_ok=True)
            self._path = leases / f"{random_id()}.json"
            record = {"cwd": str(selected), "pid": os.getpid()}
            if state_path is not None:
                record["state_path"] = str(Path(state_path).resolve())
            with self._path.open("x", encoding="utf-8") as stream:
                json.dump(record, stream)

    def close(self):
        self._path.unlink(missing_ok=True)

    def __enter__(self):
        return self

    def __exit__(self, _error_type, _error, _traceback):
        self.close()


class DirectoryAdmission:
    """Serialize admission against removal, never wait for another operation."""

    def __init__(self, directory, *, removing=False):
        self._root = session_root(directory)
        self._removing = removing
        self._stream = None

    def __enter__(self):
        self._root.mkdir(parents=True, exist_ok=True)
        stream = (self._root / DIRECTORY_LEASE_LOCK_FILENAME).open("a+b")
        kind = fcntl.LOCK_EX if self._removing else fcntl.LOCK_SH
        try:
            fcntl.flock(stream.fileno(), kind | fcntl.LOCK_NB)
        except BlockingIOError as error:
            stream.close()
            message = "directory admission or removal is in progress; retry"
            raise ValueError(message) from error
        except BaseException:
            stream.close()
            raise
        self._stream = stream
        return self

    def __exit__(self, _error_type, _error, _traceback):
        if self._stream is not None:
            self._stream.close()
            self._stream = None


class DirectoryRemoval:
    """Hold admission closed while checking leases and removing a worktree."""

    def __init__(self, directory, target):
        self._directory = directory
        self._target = Path(target).resolve()
        self._admission = DirectoryAdmission(directory, removing=True)

    def __enter__(self):
        self._admission.__enter__()
        try:
            if directory_in_use(self._directory, self._target):
                message = (
                    f"directory is in use by an active call: {self._target}"
                )
                raise ValueError(message)
        except BaseException:
            self._admission.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, error_type, error, traceback):
        self._admission.__exit__(error_type, error, traceback)


def directory_in_use(directory, target):
    root = session_root(directory)
    target = Path(target).resolve()
    for path in (root / DIRECTORY_LEASE_DIRECTORY).glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue  # The admitted call finished during the scan.
        if (
            not isinstance(record, dict)
            or type(record.get("pid")) is not int
            or record["pid"] <= 0
            or not isinstance(record.get("cwd"), str)
            or not Path(record["cwd"]).is_absolute()
        ):
            message = f"invalid active directory record: {path}"
            raise ValueError(message)
        selected = Path(record["cwd"])
        if "state_path" in record:
            state_path = record["state_path"]
            if (
                not isinstance(state_path, str)
                or not Path(state_path).is_absolute()
            ):
                message = f"invalid active directory record: {path}"
                raise ValueError(message)
            try:
                selected = _saved_directory(state_path)
            except (OSError, ValueError) as error:
                if not path.exists():
                    continue
                message = f"cannot read active directory state: {state_path}"
                raise ValueError(message) from error
        if not selected.is_relative_to(target):
            continue
        try:
            os.kill(record["pid"], 0)
        except ProcessLookupError as error:
            message = (
                "directory ownership is uncertain after the call owner exited; "
                "inspect surviving subprocesses and lease "
                f"{path} before removal"
            )
            raise ValueError(message) from error
        except PermissionError:
            return True
        return True
    return False
