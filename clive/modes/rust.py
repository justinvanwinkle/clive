from pathlib import Path

from clive.modes.lsp import LspMode
from clive.modes.rust_tools import RustAnalyzerEnvironment
from clive.paths import managed_cache_root


class RustMode(LspMode):
    def __init__(
        self,
        root,
        command=None,
        *,
        shutdown,
        reader_shutdown_timeout_seconds,
        analyzer_version,
        install_timeout_seconds,
        request_timeout_seconds,
        lock_poll_seconds,
    ):
        pre_install = None
        if command is None:
            environment = RustAnalyzerEnvironment(
                managed_cache_root(),
                analyzer_version,
                install_timeout_seconds=install_timeout_seconds,
                lock_poll_seconds=lock_poll_seconds,
            )
            command = environment.command
            pre_install = environment.install
        super().__init__(
            root,
            command,
            {".rs": "rust"},
            _diagnostics_kind(root),
            "Rust",
            _initialization_options(root),
            shutdown=shutdown,
            reader_shutdown_timeout_seconds=reader_shutdown_timeout_seconds,
            request_timeout_seconds=request_timeout_seconds,
            wait_for_quiescence=True,
            pre_install=pre_install,
        )


def _initialization_options(root):
    root = Path(root).resolve()

    def options(path):
        if path is None:
            return None
        path = Path(path).resolve()
        if _has_cargo_project(root, path):
            return None
        return {"linkedProjects": [str(path)], "checkOnSave": False}

    return options


def _diagnostics_kind(root):
    root = Path(root).resolve()

    def kind(path):
        if _has_cargo_project(root, Path(path).resolve()):
            return "push"
        return "pull"

    return kind


def _has_cargo_project(root, path):
    current = path.parent
    while current == root or root in current.parents:
        if (current / "Cargo.toml").is_file():
            return True
        if current == root:
            break
        current = current.parent
    return False
