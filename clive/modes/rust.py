"""Rust language mode backed by rust-analyzer."""

from pathlib import Path

from clive.modes.lsp import LspMode
from clive.modes.rust_tools import rust_cache_root
from clive.modes.rust_tools import RustAnalyzerEnvironment


class RustMode(LspMode):
    def __init__(
        self,
        root,
        command=None,
        *,
        analyzer_version,
        install_timeout_seconds,
        request_timeout_seconds,
    ):
        if command is None:
            environment = RustAnalyzerEnvironment(
                rust_cache_root(),
                analyzer_version,
                install_timeout_seconds=install_timeout_seconds,
            )
            command = environment.command
        super().__init__(
            root,
            command,
            {".rs": "rust"},
            "pull",
            "Rust",
            _initialization_options(root),
            request_timeout_seconds=request_timeout_seconds,
            wait_for_quiescence=True,
        )


def _initialization_options(root):
    root = Path(root).resolve()

    def options(path):
        path = Path(path).resolve()
        current = path.parent
        while current == root or root in current.parents:
            if (current / "Cargo.toml").is_file():
                return None
            if current == root:
                break
            current = current.parent
        return {"linkedProjects": [str(path)], "checkOnSave": False}

    return options
