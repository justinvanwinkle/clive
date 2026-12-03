from pathlib import Path

from clive.modes.lsp import LspMode
from clive.modes.typescript_tools import TypeScriptToolEnvironment
from clive.paths import managed_cache_root

_LANGUAGE_IDS = {
    ".ts": "typescript",
    ".tsx": "typescriptreact",
    ".js": "javascript",
    ".jsx": "javascriptreact",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".mts": "typescript",
    ".cts": "typescript",
}


class TypeScriptMode(LspMode):
    def __init__(
        self,
        root,
        command,
        *,
        shutdown,
        reader_shutdown_timeout_seconds,
        bun_version,
        install_timeout_seconds,
        request_timeout_seconds,
        lock_poll_seconds,
    ):
        project_tsserver = (
            Path(root) / "node_modules" / "typescript" / "lib" / "tsserver.js"
        )
        fallback_tsserver = None
        pre_install = None
        if command is None:
            environment = TypeScriptToolEnvironment(
                managed_cache_root(),
                bun_version,
                install_timeout_seconds=install_timeout_seconds,
                lock_poll_seconds=lock_poll_seconds,
            )
            command = environment.command
            pre_install = environment.install
            fallback_tsserver = environment.tsserver_path
        initialization_options = None
        tsserver_path = fallback_tsserver
        if project_tsserver.is_file():
            tsserver_path = project_tsserver
        if tsserver_path is not None:
            initialization_options = {
                "tsserver": {"path": str(tsserver_path.resolve())}
            }
        super().__init__(
            root,
            command,
            _LANGUAGE_IDS,
            "push",
            "TypeScript",
            initialization_options,
            shutdown=shutdown,
            reader_shutdown_timeout_seconds=reader_shutdown_timeout_seconds,
            request_timeout_seconds=request_timeout_seconds,
            pre_install=pre_install,
        )
