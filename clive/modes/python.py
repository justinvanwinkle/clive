"""Python file mode backed by ty's language server."""

from clive.modes.lsp import _display_diagnostic_path
from clive.modes.lsp import LspError
from clive.modes.lsp import LspMode

DEFAULT_REQUEST_TIMEOUT_SECONDS = 60

_LANGUAGE_IDS = {".py": "python", ".pyi": "python"}


class PythonMode(LspMode):
    def __init__(self, root, command, *, request_timeout_seconds):
        super().__init__(
            root,
            command,
            _LANGUAGE_IDS,
            "pull",
            "ty",
            request_timeout_seconds=request_timeout_seconds,
        )


__all__ = [
    "DEFAULT_REQUEST_TIMEOUT_SECONDS",
    "LspError",
    "PythonMode",
    "_display_diagnostic_path",
]
