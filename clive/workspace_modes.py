import threading
from pathlib import Path

from clive.mode_router import ModeRouter
from clive.session.ownership import ResourceOwner


class WorkspaceModes:
    """Own language-server state separately for each call directory."""

    def __init__(self, root, factory, *, owner=None):
        self._root = Path(root).resolve()
        self._factory = factory
        self._lock = threading.Lock()
        self._workspaces = {}
        self._mode_owner = ResourceOwner()
        self._closed = False
        if owner is not None:
            owner.add(self)

    def modes(self, directory=None):
        root = self._directory(directory)
        info = root.stat()
        workspace = root, info.st_dev, info.st_ino
        with self._lock:
            if self._closed:
                message = "workspace language modes are closed"
                raise RuntimeError(message)
            if workspace not in self._workspaces:
                # Construction does not start language-server processes. Keep
                # admission serialized so one directory has only one owner.
                # Retain owners for replaced directories until shutdown: an
                # admitted call may still hold one of them.
                modes = tuple(self._factory(root))
                for mode in modes:
                    self._mode_owner.add(mode)
                self._workspaces[workspace] = modes
            return self._workspaces[workspace]

    def endpoints(self, directory=None):
        records = []
        for mode in self.modes(directory):
            for record in mode.declared_capabilities():
                records.append((mode, record))
        return tuple(records)

    def router(self, directory=None):
        return ModeRouter(self.modes(directory))

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._workspaces.clear()
        self._mode_owner.close()

    def __enter__(self):
        with self._lock:
            if self._closed:
                message = "workspace language modes are closed"
                raise RuntimeError(message)
        return self

    def __exit__(self, _error_type, _error, _traceback):
        self.close()

    def _directory(self, directory):
        value = (
            self._root if directory is None else Path(directory).expanduser()
        )
        if not value.is_absolute():
            value = self._root / value
        root = value.resolve()
        if not root.is_dir():
            message = f"workspace cwd is not a directory: {root}"
            raise ValueError(message)
        return root
