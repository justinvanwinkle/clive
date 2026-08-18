"""Python file mode backed by ty's language server."""

from clive.modes.lsp import _display_diagnostic_path
from clive.modes.lsp import LspError
from clive.modes.lsp import LspMode

DEFAULT_REQUEST_TIMEOUT_SECONDS = 60

_LANGUAGE_IDS = {".py": "python", ".pyi": "python"}
_DIAGNOSTICS_KINDS = frozenset({"pull", "push"})


class PythonMode(LspMode):
    def __init__(
        self,
        root,
        command,
        *,
        request_timeout_seconds,
        servers=(),
    ):
        super().__init__(
            root,
            command,
            _LANGUAGE_IDS,
            "pull",
            "ty",
            request_timeout_seconds=request_timeout_seconds,
        )
        for index, server in enumerate(servers):
            _validate_server(server, index)
            self.add_server(
                root,
                server["command"],
                _LANGUAGE_IDS,
                server["diagnostics_kind"],
                server["name"],
                request_timeout_seconds=server.get(
                    "request_timeout_seconds", request_timeout_seconds
                ),
            )


def _validate_server(server, index):
    required = {"name", "command", "diagnostics_kind"}
    optional = {"request_timeout_seconds"}
    if not isinstance(server, dict) or not required <= server.keys():
        message = (
            f"python.servers[{index}] needs name, command, and "
            "diagnostics_kind"
        )
        raise ValueError(message)
    unexpected = server.keys() - required - optional
    if unexpected:
        names = ", ".join(sorted(unexpected))
        message = f"python.servers[{index}] has unknown settings: {names}"
        raise ValueError(message)
    if (
        not isinstance(server["name"], str)
        or not server["name"]
        or not isinstance(server["command"], list)
        or not server["command"]
        or not all(isinstance(part, str) for part in server["command"])
    ):
        message = (
            f"python.servers[{index}] name must be non-empty and command "
            "must be a non-empty string array"
        )
        raise ValueError(message)
    if server["diagnostics_kind"] not in _DIAGNOSTICS_KINDS:
        message = (
            f"python.servers[{index}].diagnostics_kind must be pull or push"
        )
        raise ValueError(message)
    timeout = server.get("request_timeout_seconds")
    if timeout is not None and (
        not isinstance(timeout, int | float) or timeout <= 0
    ):
        message = (
            f"python.servers[{index}].request_timeout_seconds must be "
            "positive"
        )
        raise ValueError(message)


__all__ = [
    "DEFAULT_REQUEST_TIMEOUT_SECONDS",
    "LspError",
    "PythonMode",
    "_display_diagnostic_path",
]
