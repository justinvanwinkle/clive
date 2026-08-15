"""File-type identification and mode-server selection."""

import shlex
from pathlib import Path
from typing import Literal
from typing import NotRequired
from typing import Protocol
from typing import TypedDict

type JsonObject = dict[str, object]


class FileChange(TypedDict):
    path: str
    kind: Literal["created", "modified", "deleted", "moved"]
    moved_to: NotRequired[str]


class FilePlugin(Protocol):
    """File behavior implemented behind a mode MCP server."""

    @property
    def name(self) -> str: ...

    @property
    def file_types(self) -> frozenset[str]: ...

    def read_file(self, path: Path) -> JsonObject: ...

    def apply_patch(
        self, key: str, sections: tuple[JsonObject, ...]
    ) -> JsonObject: ...

    def undo(self, key: str) -> JsonObject: ...

    def notify_changes(self, changes: tuple[FileChange, ...]) -> None: ...


class LanguagePlugin(FilePlugin, Protocol):
    """Semantic operations implemented by programming-language modes."""

    def read_symbol(
        self, name: str, *, path: Path | None = None
    ) -> JsonObject: ...

    def goto_definition(
        self, path: Path, line: int, column: int = 0
    ) -> JsonObject: ...

    def find_references(
        self,
        path: Path,
        line: int,
        column: int = 0,
        *,
        include_declaration: bool = False,
    ) -> JsonObject: ...

    def diagnostics(
        self, paths: tuple[Path, ...] | None = None
    ) -> JsonObject: ...

    def add_imports(
        self, imports: tuple[str, ...], paths: tuple[Path, ...]
    ) -> JsonObject: ...


class FileIdentifier:
    _extension_types = {
        ".py": "python",
        ".pyi": "python",
        ".js": "javascript",
        ".jsx": "javascript",
        ".mjs": "javascript",
        ".cjs": "javascript",
        ".ts": "typescript",
        ".tsx": "typescript",
        ".mts": "typescript",
        ".cts": "typescript",
        ".rs": "rust",
        ".go": "go",
        ".xml": "xml",
        ".xsd": "xml",
        ".xsl": "xml",
        ".svg": "xml",
        ".json": "json",
        ".toml": "toml",
    }

    def identify(self, path):
        path = Path(path)
        extension_type = self._extension_types.get(path.suffix.lower())
        if extension_type is not None:
            return extension_type

        try:
            sample = path.open("rb").read(4096)
        except FileNotFoundError:
            return "text"
        if b"\x00" in sample:
            return "binary"
        try:
            text = sample.decode("utf-8")
        except UnicodeDecodeError:
            return "binary"
        return self._identify_shebang(text) or "text"

    def _identify_shebang(self, text):
        first_line = text.partition("\n")[0]
        if not first_line.startswith("#!"):
            return None
        try:
            command = shlex.split(first_line[2:])
        except ValueError:
            return None
        executable = self._shebang_executable(command)
        if executable.startswith("python"):
            return "python"
        if executable in {"node", "nodejs", "deno", "bun"}:
            return "javascript"
        return None

    def _shebang_executable(self, command):
        if not command:
            return ""
        executable = Path(command[0]).name
        if executable != "env":
            return executable
        for argument in command[1:]:
            if argument.startswith("-") or "=" in argument:
                continue
            return Path(argument).name
        return ""


class ModeRegistry:
    def __init__(self, fallback, *, preferred_modes=None):
        self._fallback = fallback
        self._preferred_modes = dict(preferred_modes or {})
        self._modes = {}
        self.register(fallback)

    def register(self, mode: FilePlugin):
        if mode.name in self._modes:
            message = f"mode {mode.name!r} is already registered"
            raise ValueError(message)
        self._modes[mode.name] = mode

    def select(self, file_type):
        preferred_name = self._preferred_modes.get(file_type)
        if preferred_name is not None:
            return self._select_preferred(file_type, preferred_name)
        candidates = [
            mode
            for mode in self._modes.values()
            if file_type in mode.file_types
        ]
        if not candidates:
            return self._fallback
        return min(candidates, key=lambda mode: mode.name)

    def _select_preferred(self, file_type, preferred_name):
        mode = self._modes.get(preferred_name)
        if mode is None:
            message = f"configured mode {preferred_name!r} is not registered"
            raise ValueError(message)
        if file_type not in mode.file_types:
            message = (
                f"configured mode {preferred_name!r} does not understand "
                f"{file_type!r}"
            )
            raise ValueError(message)
        return mode
