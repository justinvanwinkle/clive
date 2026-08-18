import fcntl
import json
import logging
import os
import re
import secrets
import shlex
import sys
import tempfile
import tomllib
from contextlib import ExitStack
from contextlib import nullcontext
from contextlib import suppress
from datetime import datetime
from datetime import UTC
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path

from clive.constants import AI_REGISTRY_FILENAME
from clive.constants import ANTHROPIC_PROVIDER
from clive.constants import CONVERSATION_LOG_FILENAME
from clive.constants import ID_ALPHABET
from clive.constants import ID_LENGTH
from clive.constants import SESSION_LOCK_FILENAME
from clive.constants import SESSION_TIMESTAMP_FORMAT
from clive.constants import SUPPORTED_PROVIDERS
from clive.editing.undo import UndoManager
from clive.logging_config import configure_logging
from clive.modes.go import GoMode
from clive.modes.python import PythonMode
from clive.modes.rust import RustMode
from clive.modes.typescript import TypeScriptMode
from clive.providers.anthropic import Anthropic
from clive.providers.anthropic import AnthropicAuth
from clive.providers.anthropic import ClaudeSubscriptionAuth
from clive.providers.codex import Codex
from clive.providers.codex_auth import CodexAuth
from clive.providers.codex_auth import CredentialStore
from clive.providers.meridian import MeridianEndpoint
from clive.session.history import load_conversation
from clive.session.history import restore_restart_history
from clive.session.history import retire_conversation
from clive.session.history import save_restart_history
from clive.session.loop import AiSession
from clive.session.loop import NewSessionRequested
from clive.session.loop import RestartRequested
from clive.session.loop import run_session
from clive.session.rendering import content_digest
from clive.session.rendering import LIGHT_GREY
from clive.session.rendering import style
from clive.session.rendering import tail_meta_log
from clive.terminal.output import filtered_terminal_output
from clive.terminal.output import UrxvtOutputFilter
from clive.terminal.screen import TerminalScreen
from clive.tools.mcp import CombinedToolClient
from clive.tools.mcp import ExternalMcpClient
from clive.tools.server import BuiltinToolServer
from clive.tools.server import ToolClient

log = logging.getLogger(__name__)

_RESTARTED_ENV = "_CLIVE_RESTARTED"
_RESTART_SESSION_ENV = "_CLIVE_RESTART_SESSION"
_SESSION_LOCK_ENV = "_CLIVE_SESSION_LOCK_FD"
_AI_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*\Z")
_SESSION_DIRECTORY = re.compile(
    rf"\d{{8}}T\d{{4}}Z_([{ID_ALPHABET}]{{{ID_LENGTH}}})_session\Z"
)


def _preserve_descriptor(descriptor):
    inheritable = True
    os.set_inheritable(descriptor, inheritable)


class Config:
    """Owns the current complete configuration dictionary."""

    def __init__(self, config_path, workspace, optional):
        self._config_path = config_path
        self._workspace = Path(workspace).resolve()
        self._project_config_path = self._workspace / ".clive" / ".clive.toml"
        self._optional = optional
        self._settings = None
        self._signatures = None
        self._reload_if_modified()

    def __enter__(self):
        self._reload_if_modified()
        settings = self._settings
        assert settings is not None
        return ConfigView(settings)

    def __exit__(self, error_type, error, traceback):
        return False

    def _reload_if_modified(self):
        signatures = _config_signatures(
            self._config_path, self._project_config_path
        )
        if self._settings is not None and signatures == self._signatures:
            return
        settings = _load_config_settings(
            self._config_path,
            self._project_config_path,
            self._workspace,
            self._optional,
        )
        self._settings = settings
        self._signatures = signatures


class SessionInUseError(Exception):
    pass


class SessionLease:
    """Own the advisory lock for one live session directory."""

    def __init__(self, session_directory, lock_file):
        self.session_directory = session_directory
        self._lock_file = lock_file

    def __enter__(self):
        return self

    def __exit__(self, _error_type, _error, _traceback):
        self.close()
        return False

    @classmethod
    def acquire(cls, session_directory):
        lease = cls.try_acquire(session_directory)
        if lease is None:
            message = f"session is already active: {session_directory}"
            raise SessionInUseError(message)
        return lease

    @classmethod
    def try_acquire(cls, session_directory):
        lock_path = session_directory / SESSION_LOCK_FILENAME
        lock_file = lock_path.open("a+b")
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_file.close()
            return None
        _preserve_descriptor(lock_file.fileno())
        return cls(session_directory, lock_file)

    @classmethod
    def inherit(cls, session_directory, descriptor_text):
        try:
            descriptor = int(descriptor_text)
            lock_status = os.fstat(descriptor)
            path_status = (session_directory / SESSION_LOCK_FILENAME).stat()
        except (OSError, TypeError, ValueError) as error:
            message = "invalid inherited session lock"
            raise RuntimeError(message) from error
        if (lock_status.st_dev, lock_status.st_ino) != (
            path_status.st_dev,
            path_status.st_ino,
        ):
            message = "inherited session lock does not match the session"
            raise RuntimeError(message)
        lock_file = os.fdopen(descriptor, "a+b", closefd=True)
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _preserve_descriptor(lock_file.fileno())
        return cls(session_directory, lock_file)

    def fileno(self):
        return self._lock_file.fileno()

    def close(self):
        if self._lock_file.closed:
            return
        fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
        self._lock_file.close()


class ConfigView:
    """A non-updating view of one complete configuration dictionary."""

    __slots__ = ("_settings",)

    def __init__(self, settings):
        self._settings = settings

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            value = self._settings[name]
        except KeyError as error:
            raise AttributeError(name) from error
        if isinstance(value, dict):
            return ConfigView(value)
        return value

    def __getitem__(self, name):
        return getattr(self, name)

    def as_dict(self):
        return dict(self._settings)


def require_free_threading():
    """Refuse a build with the GIL, which Clive's concurrency assumes off."""
    if sys._is_gil_enabled():
        message = (
            "Clive requires a free-threaded Python 3.14 build; this "
            "interpreter has the GIL enabled. Install one with "
            "'uv python install 3.14t'."
        )
        raise SystemExit(message)


def main():
    import argparse

    require_free_threading()
    restarted = os.environ.pop(_RESTARTED_ENV, None) == "1"
    restarted_session = os.environ.pop(_RESTART_SESSION_ENV, None)
    inherited_lock = os.environ.pop(_SESSION_LOCK_ENV, None)
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config", type=Path, help="path to a TOML configuration file"
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true", help="suppress startup state"
    )
    parser.add_argument(
        "-r",
        "--resume",
        metavar="CODE",
        help="resume the session whose short ID starts with CODE",
    )
    parser.add_argument(
        "--shitbox",
        action="store_true",
        help="use URxvt-compatible terminal output",
    )
    parser.add_argument("command", nargs="?", choices=("tail",))
    parser.add_argument("file", nargs="?", type=Path)
    arguments = parser.parse_args()
    output_filter = UrxvtOutputFilter() if arguments.shitbox else None
    context = (
        filtered_terminal_output(sys.stdout, output_filter)
        if output_filter is not None
        else nullcontext()
    )
    with context:
        if arguments.command == "tail":
            if arguments.resume is not None:
                parser.error("--resume cannot be used with tail")
            if arguments.file is None:
                parser.error("tail requires a file")
            with suppress(KeyboardInterrupt):
                tail_meta_log(arguments.file.expanduser())
            return
        config_owner = load_config(arguments.config)
        with config_owner as config:
            if arguments.resume is not None:
                try:
                    restarted_session = _find_session_directory(
                        config.session_root, arguments.resume
                    )
                except ValueError as error:
                    parser.error(str(error))
            restoring = restarted or restarted_session is not None
            try:
                session_directory = _run_configured(
                    arguments,
                    config,
                    restoring,
                    restarted_session,
                    inherited_lock,
                )
            except SessionInUseError as error:
                parser.error(str(error))
            if sys.stdin.isatty() and sys.stdout.isatty():
                code = _session_code(session_directory)
                print(f"Resume with: {_resume_command(sys.argv, code)}")
            return


def _run_configured(
    arguments, config, restoring, restarted_session, inherited_lock=None
):
    if restarted_session is None:
        session_directory = create_session_directory(config.session_root)
        lease = SessionLease.acquire(session_directory)
        conversation = []
        switch_notice = None
    else:
        session_directory = Path(restarted_session)
        lease = _resume_session_lease(session_directory, inherited_lock)
        conversation, switch_notice = _restore_session(
            config, session_directory
        )
    configure_logging(session_directory)
    log.info(
        "session opened directory=%s restoring=%s", session_directory, restoring
    )
    with lease:
        try:
            result = _run_leased_session(
                arguments,
                config,
                restoring,
                session_directory,
                conversation,
                switch_notice,
                lease,
            )
        except BaseException:
            log.exception("session failed")
            raise
        log.info("session closed")
        return result


def _run_leased_session(
    arguments,
    config,
    restoring,
    session_directory,
    conversation,
    switch_notice,
    lease,
):
    log.debug(
        "composing session provider=%s model=%s tools_enabled=%s",
        config.provider,
        config[config.provider]["model"],
        config.tools["enabled"],
    )
    model_client = _create_model_client(
        config, session_directory.name.removesuffix("_session")
    )
    ai_definitions = _configured_ais(config)
    secondary_clients = [
        _create_model_client(
            config,
            f"{session_directory.name.removesuffix('_session')}-{item['name']}",
            provider=item["provider"],
            model=item["model"],
        )
        for item in ai_definitions
        if not item["primary"]
    ]
    secondary_conversations = _prepare_ai_registry(
        session_directory, ai_definitions, restoring
    )
    log.info(
        "AI registry prepared count=%d names=%s",
        len(ai_definitions),
        ",".join(item["name"] for item in ai_definitions),
    )
    terminal_screen = TerminalScreen()
    tool_client, modes = _compose_tools(
        config, model_client, session_directory, terminal_screen
    )
    log.info(
        "tools composed enabled=%s modes=%d",
        tool_client is not None,
        len(modes),
    )
    color = (
        config.display["color"]
        and os.environ.get("NO_COLOR") is None
        and sys.stdout.isatty()
    )
    if config.tools["enabled"] and not model_client.supports_tools:
        notice = (
            f"tools disabled: the {config.provider} provider does not "
            "support them"
        )
        print(style(notice, LIGHT_GREY, color))
    if switch_notice is not None:
        print(style(switch_notice, LIGHT_GREY, color))
    try:
        with (
            model_client,
            ExitStack() as mode_stack,
            (session_directory / "shell.log").open(
                "a", encoding="utf-8"
            ) as shell_log,
            (session_directory / "prefix.log").open("a+b") as prefix_log,
            (session_directory / "meta.jsonl").open(
                "a", encoding="utf-8"
            ) as meta_log,
            (session_directory / CONVERSATION_LOG_FILENAME).open(
                "a", encoding="utf-8"
            ) as conversation_log,
        ):
            for mode in modes:
                mode_stack.enter_context(mode)
            if tool_client is not None:
                mode_stack.callback(tool_client.close)
            secondary_sessions = []
            compaction_target = (
                config.compaction["target_tokens"]
                if config.compaction["enabled"]
                else None
            )
            for definition, client in zip(
                (item for item in ai_definitions if not item["primary"]),
                secondary_clients,
                strict=True,
            ):
                mode_stack.enter_context(client)
                conversation_path = session_directory / definition["file"]
                secondary_log = mode_stack.enter_context(
                    conversation_path.open("a", encoding="utf-8")
                )
                secondary_sessions.append(
                    AiSession(
                        definition["name"],
                        client,
                        secondary_log,
                        secondary_conversations[definition["name"]],
                        primary=False,
                        compaction_target_tokens=compaction_target,
                    )
                )
            primary_definition = ai_definitions[0]
            ai_sessions = [
                AiSession(
                    primary_definition["name"],
                    model_client,
                    conversation_log,
                    conversation,
                    primary=True,
                    tool_client=tool_client,
                    compaction_target_tokens=compaction_target,
                ),
                *secondary_sessions,
            ]
            try:
                run_session(
                    shell_log,
                    prefix_log,
                    meta_log,
                    conversation_log,
                    model_client,
                    session_directory,
                    model_client.provider,
                    model_client.model,
                    quiet=arguments.quiet or restoring,
                    color=color,
                    release=version("clive"),
                    tool_client=tool_client,
                    max_tool_rounds=config.tools["max_rounds"],
                    max_shell_output_bytes=(
                        config.tools["max_shell_output_bytes"]
                    ),
                    initial_conversation=conversation,
                    startup_files=config.startup_files,
                    show_waiting=config.display["waiting_indicator"],
                    waiting_config=config.display.waiting,
                    carpet_id=session_directory.name,
                    terminal_screen=terminal_screen,
                    redraw_journal=restoring,
                    ai_sessions=ai_sessions,
                )
            finally:
                for ai_session in ai_sessions:
                    ai_session.close()
    except RestartRequested:
        _restart_process(
            session_directory, config.provider, lock_descriptor=lease.fileno()
        )
    except NewSessionRequested:
        _new_process()
    save_restart_history(session_directory, config.provider)
    return session_directory


def _restore_session(config, session_directory):
    previous_provider = restore_restart_history(session_directory)
    if previous_provider is None:
        previous_provider = _registered_primary_provider(session_directory)
    if previous_provider in (None, config.provider):
        conversation = load_conversation(
            session_directory / CONVERSATION_LOG_FILENAME
        )
        return conversation, None
    retire_conversation(session_directory, previous_provider)
    notice = (
        f"provider changed from {previous_provider} to {config.provider}; "
        "starting a new conversation"
    )
    return [], notice


def _registered_primary_provider(session_directory):
    path = session_directory / AI_REGISTRY_FILENAME
    if not path.is_file():
        return None
    records = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(records, list):
        return None
    primary = next(
        (
            item
            for item in records
            if isinstance(item, dict) and item.get("primary") is True
        ),
        None,
    )
    if primary is None or not isinstance(primary.get("provider"), str):
        return None
    return primary["provider"]


def _compose_tools(config, model_client, session_directory, terminal_screen):
    if not config.tools["enabled"] or not model_client.supports_tools:
        return None, ()
    undo_manager = UndoManager(
        session_directory / "undo", max_bytes=config.undo["max_bytes"]
    )
    tool_server = BuiltinToolServer(
        Path.cwd(),
        undo_manager,
        session_directory,
        shell_timeout_seconds=config.tools["shell_timeout_seconds"],
        max_shell_output_bytes=config.tools["max_shell_output_bytes"],
        terminal_screen=terminal_screen,
    )
    python_mode = PythonMode(
        Path.cwd(),
        config.python["command"],
        request_timeout_seconds=config.python["request_timeout_seconds"],
        servers=config.python["servers"],
    )
    typescript_mode = TypeScriptMode(
        Path.cwd(),
        None,
        bun_version=config.typescript["bun_version"],
        install_timeout_seconds=config.typescript["install_timeout_seconds"],
        request_timeout_seconds=config.typescript["request_timeout_seconds"],
    )
    rust_mode = RustMode(
        Path.cwd(),
        None,
        analyzer_version=config.rust["analyzer_version"],
        install_timeout_seconds=config.rust["install_timeout_seconds"],
        request_timeout_seconds=config.rust["request_timeout_seconds"],
    )
    go_mode = GoMode(
        Path.cwd(),
        None,
        gopls_version=config.go["gopls_version"],
        install_timeout_seconds=config.go["install_timeout_seconds"],
        request_timeout_seconds=config.go["request_timeout_seconds"],
        build_progress_seconds=config.go.build_progress_seconds,
        termination_timeout_seconds=config.go.termination_timeout_seconds,
    )
    tool_server.subscribe(python_mode)
    tool_server.subscribe(typescript_mode)
    tool_server.subscribe(rust_mode)
    tool_server.subscribe(go_mode)
    builtin_client = ToolClient(tool_server)
    external_client = ExternalMcpClient(config.mcps.as_dict(), Path.cwd())
    return CombinedToolClient(builtin_client, external_client), (
        python_mode,
        typescript_mode,
        rust_mode,
        go_mode,
    )


def load_config(config_path, *, workspace=None):
    optional = config_path is None
    if config_path is None:
        config_path = _default_config_path()
    config_path = config_path.expanduser().resolve()
    workspace = Path.cwd() if workspace is None else Path(workspace)
    return Config(config_path, workspace, optional)


def _load_config_settings(
    config_path, project_config_path, workspace, optional
):
    package_files = files("clive")
    packaged_config_path = package_files.joinpath("default.toml")
    startup_files = [{"path": str(packaged_config_path), "instructions": False}]
    with packaged_config_path.open("rb") as default_file:
        document = tomllib.load(default_file)
    sources = {}
    resolved_config_path = None
    if config_path.is_file():
        resolved_config_path = config_path
        startup_files.append({
            "path": str(resolved_config_path),
            "instructions": False,
        })
        with resolved_config_path.open("rb") as config_file:
            overrides = tomllib.load(config_file)
        document = _merge_config(document, overrides)
        _record_config_sources(sources, overrides, resolved_config_path)
    elif not optional:
        raise FileNotFoundError(config_path)
    if (
        project_config_path != resolved_config_path
        and project_config_path.is_file()
    ):
        startup_files.append({
            "path": str(project_config_path),
            "instructions": False,
        })
        with project_config_path.open("rb") as project_file:
            project_overrides = tomllib.load(project_file)
        document = _merge_config(document, project_overrides)
        _record_config_sources(sources, project_overrides, project_config_path)
    prompt_file = document["system_prompt_file"]
    prompt_source = sources.get(("system_prompt_file",))
    if prompt_source is None:
        prompt_path = package_files.joinpath(prompt_file)
    else:
        prompt_path = Path(prompt_file).expanduser()
        if not prompt_path.is_absolute():
            prompt_path = prompt_source.parent / prompt_path
        prompt_path = prompt_path.resolve()
    system_prompt = prompt_path.read_text(encoding="utf-8")
    startup_files.append({
        "path": str(prompt_path),
        "instructions": True,
        "digest": content_digest(prompt_path.read_bytes()),
    })
    system_prompt, instruction_path = _add_repository_instructions(
        system_prompt, workspace
    )
    if instruction_path is not None:
        startup_files.append({
            "path": str(instruction_path),
            "instructions": True,
            "digest": content_digest(instruction_path.read_bytes()),
        })
    provider = document["provider"]
    if provider not in SUPPORTED_PROVIDERS:
        message = f"unsupported provider {provider!r}"
        raise ValueError(message)
    _validate_ai_config(document)
    _validate_mcp_config(document)
    if document["compaction"]["target_tokens"] <= 0:
        message = "compaction.target_tokens must be positive"
        raise ValueError(message)
    session_root = _configured_session_root(
        document["session_root"], sources.get(("session_root",))
    )
    document["session_root"] = session_root
    document["system_prompt"] = system_prompt
    document["startup_files"] = tuple(startup_files)
    return document


def _validate_ai_config(document):
    ai = document["ai"]
    primary_name = ai["primary_name"]
    if (
        not isinstance(primary_name, str)
        or _AI_NAME.fullmatch(primary_name) is None
    ):
        message = "ai.primary_name must be a valid AI name"
        raise ValueError(message)
    secondary = ai["secondary"]
    if not isinstance(secondary, list):
        message = "ai.secondary must be an array"
        raise TypeError(message)
    names = {primary_name}
    for index, item in enumerate(secondary):
        required = {"name", "provider", "model"}
        if not isinstance(item, dict) or set(item) != required:
            message = f"ai.secondary[{index}] needs name, provider, and model"
            raise ValueError(message)
        name = item["name"]
        if not isinstance(name, str) or _AI_NAME.fullmatch(name) is None:
            message = f"ai.secondary[{index}].name must be a valid AI name"
            raise ValueError(message)
        if name in names:
            message = f"duplicate AI name: {name}"
            raise ValueError(message)
        names.add(name)
        if (
            not isinstance(item["provider"], str)
            or item["provider"] not in SUPPORTED_PROVIDERS
        ):
            message = f"unsupported provider {item['provider']!r} for AI {name}"
            raise ValueError(message)
        if not isinstance(item["model"], str) or not item["model"]:
            message = f"ai.secondary[{index}].model must be non-empty"
            raise ValueError(message)


def _configured_ais(config):
    primary = {
        "name": config.ai.primary_name,
        "provider": config.provider,
        "model": config[config.provider]["model"],
        "file": CONVERSATION_LOG_FILENAME,
        "primary": True,
    }
    secondary = [
        {**item, "file": f"conversation.{item['name']}.jsonl", "primary": False}
        for item in config.ai.secondary
    ]
    return [primary, *secondary]


def _prepare_ai_registry(session_directory, definitions, restarted):
    registry_path = session_directory / AI_REGISTRY_FILENAME
    previous = {}
    if restarted and registry_path.is_file():
        records = json.loads(registry_path.read_text(encoding="utf-8"))
        if isinstance(records, list):
            previous = {
                item["name"]: item
                for item in records
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            }
    conversations = {}
    for item in definitions:
        if item["primary"]:
            continue
        path = session_directory / item["file"]
        old = previous.get(item["name"])
        if old is not None and old.get("provider") != item["provider"]:
            old_provider = old.get("provider", "unknown")
            retired = path.with_suffix(f".{old_provider}.jsonl")
            if path.is_file():
                os.replace(path, retired)
        conversations[item["name"]] = (
            load_conversation(path) if restarted and path.is_file() else []
        )
    records = [
        {
            "name": item["name"],
            "provider": item["provider"],
            "model": item["model"],
            "file": item["file"],
            "primary": item["primary"],
        }
        for item in definitions
    ]
    registry_path.write_text(
        json.dumps(records, indent=2) + "\n", encoding="utf-8"
    )
    return conversations


def _config_signatures(config_path, project_config_path):
    packaged = Path(str(files("clive").joinpath("default.toml")))
    return (
        _file_signature(packaged),
        _file_signature(config_path),
        _file_signature(project_config_path),
    )


def _record_config_sources(sources, document, path, prefix=()):
    for key, value in document.items():
        location = (*prefix, key)
        sources[location] = path
        if isinstance(value, dict):
            _record_config_sources(sources, value, path, location)


def _file_signature(path):
    try:
        status = path.stat()
    except FileNotFoundError:
        return None
    return (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)


def _configured_session_root(value, config_path):
    if not value:
        return _default_session_root()
    session_root = Path(value).expanduser()
    if session_root.is_absolute():
        return session_root
    if config_path is None:
        message = "default session_root must be absolute"
        raise ValueError(message)
    return (config_path.parent / session_root).resolve()


def _add_repository_instructions(system_prompt, workspace):
    workspace = Path(workspace).resolve()
    for filename in ("AGENTS.md", "CLAUDE.md"):
        instruction_path = workspace / filename
        if not instruction_path.is_file():
            continue
        instructions = instruction_path.read_text(encoding="utf-8")
        separator = "\n" if system_prompt.endswith("\n") else "\n\n"
        combined = (
            f"{system_prompt}{separator}# Repository Instructions\n\n"
            f"The following instructions were loaded from `{filename}` in "
            "the workspace root. Follow them when working in this "
            f"repository.\n\n{instructions}"
        )
        return combined, instruction_path
    return system_prompt, None


def _create_model_client(config, session_id, *, provider=None, model=None):
    provider = config.provider if provider is None else provider
    if provider == ANTHROPIC_PROVIDER:
        authentication = config.anthropic["authentication"]
        provider_config = _ModelConfig(config.anthropic, model)
        if authentication == "api_key":
            auth = AnthropicAuth(os.environ.get("ANTHROPIC_API_KEY"))
            return Anthropic(auth, provider_config, config.system_prompt)
        if authentication == "subscription":
            subscription = config.anthropic["subscription"]
            auth = ClaudeSubscriptionAuth(subscription["claude_command"])
            gateway = MeridianEndpoint(
                subscription["endpoint"],
                subscription["command"],
                subscription["startup_timeout_seconds"],
            )
            return Anthropic(
                auth,
                provider_config,
                config.system_prompt,
                session_id=session_id,
                gateway=gateway,
            )
        message = f"unsupported Anthropic authentication {authentication!r}"
        raise ValueError(message)
    auth = CodexAuth(CredentialStore.default(), config.codex["oauth"])
    provider_config = _ModelConfig(config.codex, model)
    return Codex(auth, provider_config, config.system_prompt, session_id)


class _ModelConfig:
    """Override one model while retaining its provider configuration."""

    def __init__(self, config, model):
        self._config = config
        self._model = config["model"] if model is None else model

    def __getitem__(self, name):
        if name == "model":
            return self._model
        return self._config[name]


def _merge_config(defaults, overrides, path=()):
    merged = dict(defaults)
    for key, value in overrides.items():
        if key not in defaults:
            location = ".".join((*path, key))
            message = f"unknown configuration key: {location}"
            raise ValueError(message)
        default = defaults[key]
        if path == () and key == "mcps":
            if not isinstance(value, dict):
                _require_config_type(default, value, (key,))
            merged[key] = _merge_mcp_definitions(default, value)
            continue
        if isinstance(default, dict) and isinstance(value, dict):
            merged[key] = _merge_config(default, value, (*path, key))
        else:
            _require_config_type(default, value, (*path, key))
            merged[key] = value
    return merged


def _merge_mcp_definitions(defaults, overrides):
    merged = {name: dict(value) for name, value in defaults.items()}
    for name, value in overrides.items():
        if not isinstance(value, dict):
            message = f"mcps.{name} must be a table"
            raise TypeError(message)
        existing = merged.get(name, {})
        merged[name] = _merge_dynamic_table(existing, value)
    return merged


def _merge_dynamic_table(defaults, overrides):
    merged = dict(defaults)
    for key, value in overrides.items():
        default = defaults.get(key)
        if isinstance(default, dict) and isinstance(value, dict):
            merged[key] = _merge_dynamic_table(default, value)
        else:
            merged[key] = value
    return merged


def _validate_mcp_config(document):
    common = {"type", "enabled", "timeout_seconds"}
    fields = {
        "local": common | {"command", "environment", "cwd"},
        "remote": common | {"url", "headers", "user_agent"},
    }
    required = {"local": common | {"command"}, "remote": common | {"url"}}
    for name, server in document["mcps"].items():
        location = f"mcps.{name}"
        server_type = server.get("type")
        if server_type not in fields:
            message = f"{location}.type must be 'local' or 'remote'"
            raise ValueError(message)
        missing = required[server_type] - server.keys()
        if missing:
            names = ", ".join(sorted(missing))
            message = f"{location} is missing: {names}"
            raise ValueError(message)
        unknown = server.keys() - fields[server_type]
        if unknown:
            key = min(unknown)
            message = f"unknown configuration key: {location}.{key}"
            raise ValueError(message)
        _require_mcp_type(server, location, "enabled", bool)
        _require_mcp_type(server, location, "timeout_seconds", int)
        if server["timeout_seconds"] <= 0:
            message = f"{location}.timeout_seconds must be positive"
            raise ValueError(message)
        if server_type == "local":
            _require_string_list(server, location, "command")
            if "cwd" in server:
                _require_mcp_type(server, location, "cwd", str)
            if "environment" in server:
                _require_string_table(server, location, "environment")
        else:
            _require_mcp_type(server, location, "url", str)
            if "headers" in server:
                _require_string_table(server, location, "headers")
            if "user_agent" in server:
                _require_mcp_type(server, location, "user_agent", str)
                if not server["user_agent"]:
                    message = f"{location}.user_agent must not be empty"
                    raise ValueError(message)


def _require_mcp_type(server, location, key, expected):
    value = server[key]
    if type(value) is expected:
        return
    message = (
        f"{location}.{key} must be {expected.__name__}, "
        f"got {type(value).__name__}"
    )
    raise TypeError(message)


def _require_string_list(server, location, key):
    value = server[key]
    if (
        isinstance(value, list)
        and value
        and all(isinstance(item, str) for item in value)
    ):
        return
    message = f"{location}.{key} must be a non-empty string array"
    raise TypeError(message)


def _require_string_table(server, location, key):
    value = server[key]
    if isinstance(value, dict) and all(
        isinstance(name, str) and isinstance(item, str)
        for name, item in value.items()
    ):
        return
    message = f"{location}.{key} must be a string table"
    raise TypeError(message)


def _require_config_type(default, value, path):
    location = ".".join(path)
    if type(value) is not type(default):
        message = (
            f"{location} must be {type(default).__name__}, "
            f"got {type(value).__name__}"
        )
        raise TypeError(message)
    if not isinstance(default, list) or not default:
        return
    expected_types = {type(item) for item in default}
    for item in value:
        if type(item) in expected_types:
            continue
        expected = ", ".join(
            sorted(item_type.__name__ for item_type in expected_types)
        )
        message = (
            f"{location} elements must be {expected}, got {type(item).__name__}"
        )
        raise TypeError(message)


def create_session_directory(session_root):
    session_root.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime(SESSION_TIMESTAMP_FORMAT)
    while True:
        name = f"{timestamp}_{_random_id()}_session"
        session_directory = session_root / name
        try:
            session_directory.mkdir()
        except FileExistsError:
            continue
        return session_directory


def _find_session_directory(session_root, code):
    code = code.upper()
    if not 1 <= len(code) <= ID_LENGTH or any(
        character not in ID_ALPHABET for character in code
    ):
        message = "resume code must use 1 to 8 session-ID letters"
        raise ValueError(message)
    matches = []
    if session_root.is_dir():
        for path in session_root.iterdir():
            match = _SESSION_DIRECTORY.fullmatch(path.name)
            if (
                path.is_dir()
                and match is not None
                and match.group(1).startswith(code)
            ):
                matches.append(path)
    if not matches:
        message = f"no session matches {code}"
        raise ValueError(message)
    if len(matches) > 1:
        message = f"session code {code} is ambiguous; provide more letters"
        raise ValueError(message)
    return matches[0]


def _resume_session_lease(session_directory, inherited_lock):
    if inherited_lock is not None:
        return SessionLease.inherit(session_directory, inherited_lock)
    return SessionLease.acquire(session_directory)


def _session_code(session_directory):
    match = _SESSION_DIRECTORY.fullmatch(session_directory.name)
    if match is None:
        message = f"invalid session directory name: {session_directory.name}"
        raise ValueError(message)
    return match.group(1)


def _resume_command(arguments, code):
    return shlex.join([*_without_resume(arguments), "-r", code])


def _without_resume(arguments):
    command = []
    skip = False
    for argument in arguments:
        if skip:
            skip = False
            continue
        if argument in {"-r", "--resume"}:
            skip = True
            continue
        if argument.startswith("--resume="):
            continue
        command.append(argument)
    return command


def _new_process():
    arguments = _without_resume(sys.argv)
    os.execvpe(arguments[0], arguments, os.environ)


def _restart_process(
    session_directory=None, provider=None, *, lock_descriptor=None
):
    environment = {**os.environ, _RESTARTED_ENV: "1"}
    if session_directory is not None:
        session_directory = Path(session_directory)
        save_restart_history(session_directory, provider)
        environment[_RESTART_SESSION_ENV] = str(session_directory)
    if lock_descriptor is not None:
        _preserve_descriptor(lock_descriptor)
        environment[_SESSION_LOCK_ENV] = str(lock_descriptor)
    os.execvpe(sys.argv[0], sys.argv, environment)


def _random_id():
    return "".join(secrets.choice(ID_ALPHABET) for _ in range(ID_LENGTH))


def _default_session_root():
    runtime_directory = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_directory:
        return Path(runtime_directory)
    return Path(tempfile.gettempdir())


def _default_config_path():
    config_home = os.environ.get("XDG_CONFIG_HOME")
    if config_home and Path(config_home).is_absolute():
        return Path(config_home) / "clive" / "clive.toml"
    return Path.home() / ".config" / "clive" / "clive.toml"


__all__ = [
    "Config",
    "ConfigView",
    "create_session_directory",
    "load_config",
    "main",
]
