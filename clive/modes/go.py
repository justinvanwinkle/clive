from clive.constants import LSP_GO_INITIALIZATION_OPTIONS
from clive.modes.go_tools import GoToolEnvironment
from clive.modes.lsp import LspMode
from clive.paths import managed_cache_root


class GoMode(LspMode):
    def __init__(
        self,
        root,
        command=None,
        *,
        shutdown,
        reader_shutdown_timeout_seconds,
        go_version,
        gopls_version,
        install_timeout_seconds,
        request_timeout_seconds,
        build_progress_seconds,
        termination_timeout_seconds,
        lock_poll_seconds,
    ):
        pre_install = None
        process_environment = None
        if command is None:
            environment = GoToolEnvironment(
                managed_cache_root(),
                go_version,
                gopls_version,
                install_timeout_seconds=install_timeout_seconds,
                build_progress_seconds=build_progress_seconds,
                termination_timeout_seconds=termination_timeout_seconds,
                lock_poll_seconds=lock_poll_seconds,
            )
            command = environment.command
            pre_install = environment.install
            process_environment = environment.process_environment
        super().__init__(
            root,
            command,
            {".go": "go"},
            "push",
            "Go",
            dict(LSP_GO_INITIALIZATION_OPTIONS),
            shutdown=shutdown,
            reader_shutdown_timeout_seconds=reader_shutdown_timeout_seconds,
            request_timeout_seconds=request_timeout_seconds,
            pre_install=pre_install,
            environment=process_environment,
        )
