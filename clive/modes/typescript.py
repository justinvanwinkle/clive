"""TypeScript and JavaScript mode backed by typescript-language-server."""

from pathlib import Path

from clive.modes.lsp import LspMode
from clive.modes.typescript_tools import typescript_cache_root
from clive.modes.typescript_tools import TypeScriptToolEnvironment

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
        bun_version,
        install_timeout_seconds,
        request_timeout_seconds,
    ):
        project_tsserver = (
            Path(root) / "node_modules" / "typescript" / "lib" / "tsserver.js"
        )
        fallback_tsserver = None
        if command is None:
            environment = TypeScriptToolEnvironment(
                typescript_cache_root(),
                bun_version,
                install_timeout_seconds=install_timeout_seconds,
            )
            command = environment.command
            fallback_tsserver = environment.tsserver_path
        initialization_options = None
        tsserver_path = (
            project_tsserver
            if project_tsserver.is_file()
            else fallback_tsserver
        )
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
            request_timeout_seconds=request_timeout_seconds,
        )
