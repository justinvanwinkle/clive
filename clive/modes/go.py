"""Go language mode backed by gopls."""

from clive.modes.go_tools import go_cache_root
from clive.modes.go_tools import GoToolEnvironment
from clive.modes.lsp import LspMode


class GoMode(LspMode):
    def __init__(
        self,
        root,
        command=None,
        *,
        gopls_version,
        install_timeout_seconds,
        request_timeout_seconds,
        build_progress_seconds,
        termination_timeout_seconds,
    ):
        if command is None:
            environment = GoToolEnvironment(
                go_cache_root(),
                gopls_version,
                install_timeout_seconds=install_timeout_seconds,
                build_progress_seconds=build_progress_seconds,
                termination_timeout_seconds=termination_timeout_seconds,
            )
            command = environment.command
        super().__init__(
            root,
            command,
            {".go": "go"},
            "push",
            "Go",
            request_timeout_seconds=request_timeout_seconds,
        )
