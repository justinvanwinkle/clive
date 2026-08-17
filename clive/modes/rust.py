"""Rust language mode backed by rust-analyzer."""

from clive.modes.lsp import LspMode
from clive.modes.rust_tools import RustAnalyzerEnvironment
from clive.modes.rust_tools import rust_cache_root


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
            diagnostics="push",
            request_timeout_seconds=request_timeout_seconds,
        )
