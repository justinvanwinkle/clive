import argparse
import fcntl
import gzip
import hashlib
import json
import logging
import os
import shlex
import shutil
import sys
import threading
import time
import urllib.parse
import urllib.request
from contextlib import suppress
from datetime import datetime
from datetime import UTC
from importlib.metadata import version
from pathlib import Path
from typing import NamedTuple

from clive import configuration
from clive.auth import NotAuthenticated
from clive.call import CallDeadline
from clive.call import read_request
from clive.call import run_call
from clive.claude_resources import discover_claude_resources
from clive.claude_resources import SkillTool
from clive.clipboard import Clipboard
from clive.constants import AI_REGISTRY_FILENAME
from clive.constants import AIRC_LOG_FILENAME
from clive.constants import ANTHROPIC_PROVIDER
from clive.constants import CALL_EFFORT_LEVELS
from clive.constants import CODEX_PROVIDER
from clive.constants import CONVERSATION_LOG_FILENAME
from clive.constants import DEBUG_DIRECTORY
from clive.constants import ID_ALPHABET
from clive.constants import ID_LENGTH
from clive.constants import LIGHT_GREY
from clive.constants import LSP_EDIT_PROPOSAL_DIRECTORY
from clive.constants import MCP_CATALOG_DIRECTORY
from clive.constants import MCP_STARTUP_INDEX_FILENAME
from clive.constants import META_PROVIDER
from clive.constants import OPENAI_APPS_MCP_SERVER
from clive.constants import OPENAI_CATALOG_PROVIDER
from clive.constants import OPENAI_RELEASE_CONTEXT_WINDOWS
from clive.constants import OPENAI_TOOLS_MCP_SERVER
from clive.constants import QUOTA_SNAPSHOTS_FILENAME
from clive.constants import SESSION_LOCK_FILENAME
from clive.constants import SESSION_TIMESTAMP_FORMAT
from clive.constants import TERMINAL_STATE_FILENAME
from clive.constants import XAI_PROVIDER
from clive.debug_recorder import RequestRecorder
from clive.doctor import Doctor
from clive.editing.lsp_proposals import LspEditProposals
from clive.editing.undo import UndoManager
from clive.ids import random_id
from clive.ids import session_id
from clive.input_history import InputHistory
from clive.logging_config import configure_logging
from clive.mode_router import ModeError
from clive.models import list_models
from clive.models import ModelsTool
from clive.modes.go import GoMode
from clive.modes.python import PythonMode
from clive.modes.rust import RustMode
from clive.modes.typescript import TypeScriptMode
from clive.paths import managed_cache_root
from clive.paths import managed_tools_root
from clive.providers.anthropic import Anthropic
from clive.providers.anthropic import AnthropicAuth
from clive.providers.anthropic import claude_subscription_client
from clive.providers.claude_auth import ClaudeCredentialStore
from clive.providers.claude_auth import ClaudeSubscriptionAuth
from clive.providers.client import Provider
from clive.providers.codex import Codex
from clive.providers.codex_auth import CodexAuth
from clive.providers.codex_auth import CredentialStore
from clive.providers.codex_model import split_codex_model
from clive.providers.effort import anthropic_thinking_mode
from clive.providers.effort import closest_effort
from clive.providers.effort import requires_between_tools_for_none
from clive.providers.effort import resolve_effort
from clive.providers.effort import supported_efforts
from clive.providers.general import ApiKeyAuth
from clive.providers.general import GeneralProvider
from clive.providers.http import Cancellation
from clive.providers.http import external_http_response
from clive.providers.http import interruptible_http
from clive.providers.http import RequestCancelled
from clive.providers.meta_auth import MetaAuth
from clive.providers.meta_auth import MetaCredentialStore
from clive.providers.utility import UtilityClientFactory
from clive.providers.xai_auth import XaiAuth
from clive.providers.xai_auth import XaiCredentialStore
from clive.quota_snapshots import QuotaSnapshots
from clive.quotas import format_quotas
from clive.quotas import QuotaChecker
from clive.response_format import load_response_format
from clive.session.airc import AircChannel
from clive.session.conversation import ConversationHistory
from clive.session.history import require_same_provider
from clive.session.history import restore_restart_history
from clive.session.history import save_restart_history
from clive.session.journal import HistoryStore
from clive.session.loop import AiSession
from clive.session.loop import NewSessionRequested
from clive.session.loop import RestartRequested
from clive.session.loop import run_session
from clive.session.loop import SessionTimeouts
from clive.session.ownership import ResourceOwner
from clive.session.rendering import style
from clive.session.rendering import tail_meta_log
from clive.session.subagents import recover_subagents
from clive.terminal.screen import TerminalScreen
from clive.terminal.state_log import TerminalStateLog
from clive.tools.clipboard import CopyTool
from clive.tools.clipboard import PasteTool
from clive.tools.json_query import JaqEnvironment
from clive.tools.lsp import create_lsp_tools
from clive.tools.mcp import CombinedToolClient
from clive.tools.mcp import McpError
from clive.tools.mcp_cache import McpCatalogCache
from clive.tools.mcp_cache import McpCatalogSummarizer
from clive.tools.mcp_service import McpService
from clive.tools.result_filter import ToolResultFilter
from clive.tools.ripgrep import RipgrepEnvironment
from clive.tools.server import BuiltinToolServer
from clive.tools.server import ToolClient
from clive.tools.stderr import StderrTool
from clive.tools.worktree import WorktreeTool
from clive.worker_thread import Shutdown
from clive.workspace_modes import WorkspaceModes

log = logging.getLogger(__name__)

_RESTARTED_ENV = "_CLIVE_RESTARTED"
_RESTART_REPAINT_ENV = "_CLIVE_RESTART_REPAINT"
_RESTART_SESSION_ENV = "_CLIVE_RESTART_SESSION"
_SESSION_LOCK_ENV = "_CLIVE_SESSION_LOCK_FD"
_REGISTRY_FIELDS = ("name", "provider", "model", "file", "primary")


class SessionInUseError(Exception):
    pass


class SessionLease:
    """Own the advisory lock for one live session directory."""

    def __init__(self, session_directory, lock_file):
        self.session_directory = session_directory
        self._lock_file = lock_file
        os.set_inheritable(lock_file.fileno(), True)  # noqa: FBT003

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
        return cls(session_directory, lock_file)

    def fileno(self):
        return self._lock_file.fileno()

    def close(self):
        if self._lock_file.closed:
            return
        fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
        self._lock_file.close()


def require_free_threading():
    """Refuse a build with the GIL, which Clive's concurrency assumes off."""
    if sys._is_gil_enabled():
        message = (
            "Clive requires a free-threaded Python 3.15 build; this "
            "interpreter has the GIL enabled. Install one with "
            "'uv python install 3.15t'."
        )
        raise SystemExit(message)


def main():
    require_free_threading()
    restarted = os.environ.pop(_RESTARTED_ENV, None) == "1"
    restart_repaint = os.environ.pop(_RESTART_REPAINT_ENV, None) == "1"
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
        "-v",
        "--verbose",
        action="store_true",
        help="show one-shot reasoning and tool activity",
    )
    parser.add_argument(
        "-r",
        "--resume",
        metavar="CODE",
        help="resume the session whose short ID starts with CODE",
    )
    parser.add_argument(
        "--model",
        metavar="ALIAS|PROVIDER/MODEL",
        help="override the configured model",
    )
    parser.add_argument(
        "-p",
        "--prompt",
        metavar="INSTRUCTIONS",
        help="send one prompt and exit",
    )
    parser.add_argument(
        "--install-tools",
        action="store_true",
        help="install managed mode tools and load configured MCP servers",
    )
    parser.add_argument(
        "--response-format",
        choices=("text", "json"),
        help="one-shot final output format (default: text)",
    )
    parser.add_argument(
        "--response-schema",
        type=Path,
        metavar="FILE",
        help="constrain one-shot JSON output with a JSON Schema file",
    )
    parser.add_argument(
        "--quotas",
        "--quota",
        action="store_true",
        help="show quotas for every configured provider and exit",
    )
    parser.add_argument(
        "--json", action="store_true", help="print quota results as JSON"
    )
    parser.add_argument(
        "command", nargs="?", choices=("tail", "models", "call")
    )
    parser.add_argument(
        "--effort", choices=CALL_EFFORT_LEVELS, help="requested thinking level"
    )
    parser.add_argument(
        "--input-format", choices=("text", "json"), help="clean-call input"
    )
    parser.add_argument(
        "--output-format", choices=("text", "json"), help="clean-call output"
    )
    parser.add_argument(
        "--timeout", type=float, help="clean-call total deadline in seconds"
    )
    parser.add_argument(
        "--max-tokens", type=int, help="clean-call output token limit"
    )
    parser.add_argument(
        "--all", action="store_true", help="include suppressed models"
    )
    parser.add_argument("value", nargs="?")
    arguments = parser.parse_intermixed_args()
    if arguments.command == "call":
        if arguments.model is None:
            parser.error("call requires --model ALIAS or PROVIDER/MODEL")
        if any((
            arguments.quiet,
            arguments.verbose,
            arguments.resume,
            arguments.prompt,
            arguments.install_tools,
            arguments.quotas,
            arguments.json,
            arguments.all,
        )):
            parser.error("call cannot be combined with session options")
    elif any(
        value is not None
        for value in (
            arguments.input_format,
            arguments.output_format,
            arguments.timeout,
            arguments.max_tokens,
        )
    ):
        parser.error("clean-call options require the call command")
    if arguments.json and not arguments.quotas:
        parser.error("--json requires --quota")
    if arguments.quotas and any((
        arguments.install_tools,
        arguments.command,
        arguments.value,
        arguments.model,
        arguments.resume,
        arguments.prompt,
        arguments.effort,
    )):
        parser.error("--quotas cannot be combined with a session")
    if (
        (
            arguments.response_format is not None
            or arguments.response_schema is not None
        )
        and arguments.prompt is None
        and arguments.command != "call"
    ):
        parser.error("response format options require --prompt or call")
    try:
        response_format = load_response_format(
            arguments.response_format, arguments.response_schema
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if arguments.all and arguments.command != "models":
        parser.error("--all can only be used with models")
    shutdown = Shutdown()
    with shutdown:
        if arguments.command == "call":
            _run_call_command(arguments, response_format)
            return
        input_history = InputHistory()
        config_owner = configuration.load_config(arguments.config)
        if arguments.command == "tail":
            _reject_session_options(parser, arguments, "tail")
            if arguments.value is None:
                parser.error("tail requires a file")
            with config_owner as config, suppress(KeyboardInterrupt):
                tail_meta_log(
                    Path(arguments.value).expanduser(),
                    config.timeouts.log_tail_poll_seconds,
                    config.display.pygments_style,
                )
            return
        with config_owner as config:
            if arguments.quotas:
                checker = QuotaChecker(
                    config.quotas, oauth_beta=config.anthropic.oauth_beta
                )
                results = checker.check(_configured_quota_targets(config))
                now = datetime.now(UTC)
                snapshots = QuotaSnapshots(
                    managed_tools_root() / QUOTA_SNAPSHOTS_FILENAME,
                    max_samples=config.quotas.history_max_samples,
                )
                projections = snapshots.capture(
                    results,
                    now,
                    lookback_seconds=config.quotas.lookback_seconds,
                )
                if arguments.json:
                    print(
                        json.dumps(
                            [result.as_dict() for result in results], indent=2
                        )
                    )
                    return
                print(
                    format_quotas(
                        results,
                        color=config.display.color and sys.stdout.isatty(),
                        now=now,
                        projections=projections,
                        columns=shutil.get_terminal_size().columns,
                    )
                )
                return
            if arguments.install_tools:
                if any((
                    arguments.command,
                    arguments.value,
                    arguments.model,
                    arguments.resume,
                    arguments.prompt,
                    arguments.effort,
                )):
                    parser.error(
                        "--install-tools cannot be combined with a session"
                    )
                try:
                    _install_tools(config, shutdown)
                except (
                    McpError,
                    ModeError,
                    OSError,
                    TimeoutError,
                    ValueError,
                ) as error:
                    parser.error(str(error))
                return
            if arguments.command == "models":
                _reject_session_options(parser, arguments, "models")
                print(
                    "Fetching model catalog from "
                    f"{config.models.catalog_url}...",
                    file=sys.stderr,
                    flush=True,
                )
                try:
                    for name in _available_models(
                        config,
                        arguments.value,
                        all=arguments.all,
                        cancel=Cancellation(),
                    ):
                        print(name)
                    aliases = []
                    for alias, target in sorted(
                        config.model_aliases.as_dict().items()
                    ):
                        if (
                            arguments.value is None
                            or target.partition("/")[0] == arguments.value
                        ):
                            aliases.append(f"{alias} -> {target}")
                    if aliases:
                        print("\nAliases:")
                        print("\n".join(aliases))
                except (OSError, ValueError) as error:
                    parser.error(str(error))
                return
            if arguments.value is not None:
                parser.error("unexpected argument")
            if arguments.prompt is not None and not arguments.prompt.strip():
                parser.error("--prompt requires non-whitespace instructions")
            try:
                model_target = _select_model(config, arguments.model)
            except ValueError as error:
                parser.error(str(error))
            if arguments.resume is not None:
                try:
                    restarted_session = _find_session_directory(
                        config.session_root, arguments.resume
                    )
                except ValueError as error:
                    parser.error(str(error))
            restoring = restarted or restarted_session is not None
            redraw_journal = restart_repaint or (
                not restarted and arguments.resume is not None
            )
            try:
                session_directory = _run_configured(
                    arguments,
                    config,
                    restoring,
                    redraw_journal,
                    restarted_session,
                    inherited_lock,
                    input_history,
                    shutdown,
                    model_target=model_target,
                    response_format=response_format,
                )
                if response_format is not None:
                    response_format.publish(sys.stdout)
            except SessionInUseError as error:
                parser.error(str(error))
            except KeyboardInterrupt:
                if arguments.prompt is None:
                    raise
                print("interrupted", file=sys.stderr)
                raise SystemExit(130) from None
            if (
                arguments.prompt is None
                and sys.stdin.isatty()
                and sys.stdout.isatty()
            ):
                code = _session_code(session_directory)
                print(f"Resume with: {_resume_command(sys.argv, code)}")
            return


def _run_call_command(arguments, response_format):
    try:
        request = read_request(
            arguments.value,
            arguments.input_format or "text",
            sys.stdin,
            max_tokens=arguments.max_tokens,
        )
        owner = configuration.load_config(
            arguments.config, include_instructions=False
        )
        with owner as config:
            target = _select_model(config, arguments.model)
            if arguments.timeout is None:
                timeout = config.call.timeout_seconds
            else:
                timeout = arguments.timeout
            with CallDeadline(timeout):
                status = _call_configured(
                    arguments, config, target, request, response_format, timeout
                )
        if status:
            print("clive call: response did not complete", file=sys.stderr)
            raise SystemExit(status)
    except KeyboardInterrupt:
        print("clive call: cancelled", file=sys.stderr)
        raise SystemExit(130) from None
    except BrokenPipeError:
        raise SystemExit(1) from None
    except Exception as error:
        print(f"clive call: {error}", file=sys.stderr)
        raise SystemExit(1) from None


def _call_configured(
    arguments, config, target, request, response_format, timeout
):
    requested = arguments.effort or config.call.reasoning_effort
    settings = configuration.provider_config(config, target.provider)
    if configuration.is_builtin_provider(config, target.provider):
        protocol = None
    else:
        protocol = settings["protocol"]
    effective = _call_effort(config, target, requested, protocol, timeout)
    provider = _create_provider(
        config, target.provider, catalog_fallback=target.model
    )
    with provider.client(model=target.model, system_prompt="") as client:
        client.set_reasoning_effort(effective)
        return run_call(
            client,
            request,
            output=sys.stdout,
            output_format=arguments.output_format or "text",
            timeout_seconds=timeout,
            requested_effort=requested,
            effective_effort=effective,
            response_format=(
                None if response_format is None else response_format.api_format
            ),
        )


def _call_effort(config, target, requested, protocol, timeout):
    try:
        return resolve_effort(
            target.provider, target.model, requested, protocol=protocol
        )
    except ValueError:
        # Catalog capabilities cover models without a built-in profile.
        settings = configuration.provider_config(config, target.provider)
        catalog_name = settings.get("catalog") or target.provider
        catalog = ModelCatalog(
            config.models.catalog_url,
            min(config.models.request_timeout_seconds, timeout),
            provider_aliases=config.models.provider_aliases.as_dict(),
            cancel=Cancellation(),
        )
        metadata = catalog.model(catalog_name, target.model)
        return resolve_effort(
            target.provider,
            target.model,
            requested,
            protocol=protocol,
            metadata=metadata,
        )


def _reject_session_options(parser, arguments, command):
    options = vars(arguments)
    for name in ("model", "resume", "prompt", "effort"):
        if options[name] is not None:
            parser.error(f"--{name} cannot be used with {command}")


class ModelTarget(NamedTuple):
    provider: str
    model: str


def _select_model(config, value):
    if value is None:
        provider = config.provider
        settings = configuration.provider_config(config, provider)
        return ModelTarget(provider, settings["model"])
    if "/" not in value:
        try:
            value = config.model_aliases[value]
        except KeyError as error:
            message = f"unknown model alias: {value}"
            raise ValueError(message) from error
    provider, separator, model = value.partition("/")
    if not separator or not provider or not model:
        message = "model must use PROVIDER/MODEL format"
        raise ValueError(message)
    if provider not in configuration.provider_names(config):
        message = f"unsupported provider: {provider}"
        raise ValueError(message)
    return ModelTarget(provider, model)


def _available_models(config, provider, *, all, cancel):
    available = configuration.provider_names(config)
    providers = available if provider is None else (provider,)
    unsupported = set(providers) - available
    if unsupported:
        message = f"unsupported provider: {unsupported.pop()}"
        raise ValueError(message)
    catalog = ModelCatalog(
        config.models.catalog_url,
        config.models.request_timeout_seconds,
        provider_aliases=config.models.provider_aliases.as_dict(),
        cancel=cancel,
    )
    configured = {
        name: _create_provider(config, name, catalog=catalog)
        for name in providers
    }
    return list_models(configured, provider, all=all)


class ModelCatalog:
    def __init__(self, url, timeout, *, provider_aliases, cancel, opener=None):
        self._provider_aliases = provider_aliases
        if urllib.parse.urlsplit(url).scheme != "https":
            message = "models.catalog_url must use HTTPS"
            raise ValueError(message)
        self._url = url
        self._timeout = timeout
        self._opener = opener
        self.cancel = cancel
        self._document = None
        self._loaded = False
        self._document_lock = threading.Lock()

    def models(self, provider, fallback):
        catalog_provider = self._provider_aliases.get(provider, provider)
        document = self._load_document()
        try:
            models = document[catalog_provider]["models"]
        except (KeyError, TypeError) as error:
            if fallback is not None:
                return (fallback,)
            message = f"model catalog has no {provider} provider"
            raise ValueError(message) from error
        names = set(models)
        if catalog_provider == OPENAI_CATALOG_PROVIDER:
            names.update(OPENAI_RELEASE_CONTEXT_WINDOWS)
        return tuple(sorted(names))

    def model(self, provider, model):
        model = self.base_model(provider, model)
        catalog_provider = self._provider_aliases.get(provider, provider)
        document = self._load_document()
        if not isinstance(document, dict):
            message = "model catalog document is invalid"
            raise ValueError(message)
        try:
            value = document[catalog_provider]["models"][model]
        except (KeyError, TypeError) as error:
            if (
                catalog_provider == OPENAI_CATALOG_PROVIDER
                and model in OPENAI_RELEASE_CONTEXT_WINDOWS
            ):
                return {
                    "limit": {"context": OPENAI_RELEASE_CONTEXT_WINDOWS[model]},
                    "reasoning": True,
                    "reasoning_options": [
                        {
                            "type": "effort",
                            "values": list(CALL_EFFORT_LEVELS[1:]),
                        }
                    ],
                }
            message = f"model catalog has no {provider}/{model} model"
            raise ValueError(message) from error
        if not isinstance(value, dict):
            message = f"model catalog has invalid {provider}/{model} model"
            raise ValueError(message)
        return value

    @staticmethod
    def base_model(provider, model):
        if provider == CODEX_PROVIDER:
            return split_codex_model(model)[0]
        return model

    def _load_document(self):
        # Session agents and usage reports share this catalog across threads.
        if not self._document_lock.acquire(timeout=self._timeout):
            message = "timed out waiting to load the model catalog"
            raise TimeoutError(message)
        try:
            if not self._loaded:
                request = urllib.request.Request(
                    self._url,
                    headers={
                        "User-Agent": "clive models",
                        "Accept-Encoding": "gzip",
                    },
                )
                with (
                    interruptible_http(
                        self.cancel, opener=self._opener
                    ) as open_request,
                    external_http_response(
                        request, timeout=self._timeout, opener=open_request
                    ) as response,
                ):
                    encoding = response.headers.get(
                        "Content-Encoding", "identity"
                    )
                    if encoding == "gzip":
                        with gzip.GzipFile(fileobj=response) as decoded:
                            self._document = json.load(decoded)
                    elif encoding == "identity":
                        self._document = json.load(response)
                    else:
                        message = (
                            "unsupported model catalog content encoding "
                            f"{encoding!r}"
                        )
                        raise ValueError(message)
                self._loaded = True
            return self._document
        finally:
            self._document_lock.release()

    def context_window(self, provider, model, *, catalog_provider=None):
        model = self.base_model(provider, model)
        override = f'models.context_windows."{provider}/{model}"'
        metadata_provider = (
            provider if catalog_provider is None else catalog_provider
        )
        try:
            metadata = self.model(metadata_provider, model)
        except (OSError, ValueError) as error:
            source = self._provider_aliases.get(
                metadata_provider, metadata_provider
            )
            if isinstance(error, OSError) and source == OPENAI_CATALOG_PROVIDER:
                window = OPENAI_RELEASE_CONTEXT_WINDOWS.get(model)
                if window is not None:
                    return window
            message = (
                f"context window for {provider}/{model} is unavailable: "
                f"{error}; set {override} to a positive integer"
            )
            raise ValueError(message) from error
        limit = metadata.get("limit")
        value = limit.get("context") if isinstance(limit, dict) else None
        if type(value) is int and value > 0:
            return value
        message = (
            f"model catalog has no positive context window for "
            f"{provider}/{model}; set {override} to a positive integer"
        )
        raise ValueError(message)


def _run_configured(
    arguments,
    config,
    restoring,
    redraw_journal,
    restarted_session,
    inherited_lock,
    input_history,
    shutdown,
    *,
    model_target,
    response_format=None,
):
    if restarted_session is None:
        session_directory = create_session_directory(config.session_root)
        lease = SessionLease.acquire(session_directory)
    else:
        session_directory = Path(restarted_session)
        lease = _resume_session_lease(session_directory, inherited_lock)

    with lease:
        if restarted_session is not None:
            _restore_session(
                model_target.provider, session_directory, input_history
            )
        configure_logging(session_directory)
        terminal_screen = TerminalScreen()
        terminal_state_log = TerminalStateLog(
            session_directory / TERMINAL_STATE_FILENAME, terminal_screen
        )
        terminal_state_log.capture("startup")
        log.info(
            "session opened directory=%s restoring=%s",
            session_directory,
            restoring,
        )
        try:
            try:
                owner = ResourceOwner()
                try:
                    _run_leased_session(
                        arguments,
                        config,
                        restoring,
                        redraw_journal,
                        session_directory,
                        input_history,
                        shutdown,
                        terminal_screen,
                        terminal_state_log,
                        owner=owner,
                        model_target=model_target,
                        response_format=response_format,
                    )
                finally:
                    owner.close()
            except RestartRequested as restart:
                _restart_process(
                    session_directory,
                    model_target.provider,
                    input_history,
                    repaint=restart.repaint,
                    lock_descriptor=lease.fileno(),
                )
            except NewSessionRequested:
                command = _without_resume(sys.argv)
                os.execvpe(command[0], command, os.environ)
            save_restart_history(
                session_directory, model_target.provider, input_history
            )
        except BaseException:
            log.exception("session failed")
            raise
        finally:
            terminal_state_log.capture("exit")
        log.info("session closed")
        return session_directory


def _run_leased_session(
    arguments,
    config,
    restoring,
    redraw_journal,
    session_directory,
    input_history,
    shutdown,
    terminal_screen,
    terminal_state_log,
    *,
    owner,
    model_target,
    response_format=None,
):
    log.debug(
        "composing session provider=%s model=%s tools_enabled=%s",
        model_target.provider,
        model_target.model,
        config.tools.enabled,
    )
    prompt_cache_key = session_directory.name
    recorder = None
    if config.debug["record_requests"]:
        recorder = RequestRecorder(
            session_directory / DEBUG_DIRECTORY,
            record_bodies=config.debug["record_bodies"],
        )
    if restoring:
        recover_subagents(session_directory)
    system_prompt = None
    if response_format is not None:
        system_prompt = response_format.system_prompt(config.system_prompt)
    model_client = _create_model_client(
        config,
        provider=model_target.provider,
        model=model_target.model,
        prompt_cache_key=prompt_cache_key,
        recorder=recorder,
        system_prompt=system_prompt,
        owner=owner,
    )
    if arguments.effort is not None:
        effective = closest_effort(
            arguments.effort, model_client.supported_efforts()
        )
        model_client.set_reasoning_effort(effective)
    if response_format is not None:
        model_client.validate_response_format(response_format.api_format)
    claude_resources = discover_claude_resources(Path.cwd())
    ai_definitions = _configured_ais(config, model_target)
    secondary_clients = []
    for item in ai_definitions:
        if item["primary"]:
            continue
        client = _create_model_client(
            config,
            provider=item["provider"],
            model=item["model"],
            prompt_cache_key=f"{prompt_cache_key}-{item['name']}",
            recorder=recorder,
            owner=owner,
        )
        secondary_clients.append((item, client))
    secondary_histories = _prepare_ai_registry(
        session_directory, ai_definitions, restoring, owner=owner
    )
    history = ConversationHistory(
        HistoryStore(session_directory / CONVERSATION_LOG_FILENAME), owner=owner
    )
    log.info(
        "AI registry prepared count=%d names=%s",
        len(ai_definitions),
        ",".join(item["name"] for item in ai_definitions),
    )
    clipboard = Clipboard(
        timeout_seconds=config.clipboard.timeout_seconds,
        max_bytes=config.paste.max_bytes,
    )
    paste_command = PasteTool(
        clipboard, session_directory, max_bytes=config.paste.max_bytes
    )
    copy_command = CopyTool(
        clipboard, Path.cwd(), max_bytes=config.paste.max_bytes
    )
    clipboard_tools = []
    if config.clipboard.ai_read:
        clipboard_tools.append(paste_command)
    if config.clipboard.ai_write:
        clipboard_tools.append(copy_command)
    tool_client, workspace_modes, external_client = _compose_tools(
        config,
        model_client,
        session_directory,
        terminal_screen,
        shutdown,
        claude_resources.skills,
        owner=owner,
        clipboard_tools=clipboard_tools,
        stderr_output=(sys.stderr if arguments.prompt is not None else None),
    )
    log.info(
        "tools composed enabled=%s modes=%d",
        tool_client is not None,
        int(workspace_modes is not None),
    )
    pricing_catalog = ModelCatalog(
        config.models.catalog_url,
        config.models.request_timeout_seconds,
        provider_aliases=config.models.provider_aliases.as_dict(),
        cancel=Cancellation(),
    )
    providers = {
        name: _create_provider(
            config,
            name,
            catalog=pricing_catalog,
            prompt_cache_key=prompt_cache_key,
            recorder=recorder,
        )
        for name in configuration.provider_names(config)
    }
    doctor = Doctor(
        _doctor_llm_targets(config, providers, ai_definitions),
        mcp_client=tool_client,
        shutdown=shutdown,
        timeout_seconds=config.doctor.timeout_seconds,
        shutdown_timeout_seconds=config.timeouts.thread_shutdown_seconds,
    )
    diagnostic_stream = sys.stdout if response_format is None else sys.stderr
    color = (
        config.display.color
        and os.environ.get("NO_COLOR") is None
        and diagnostic_stream.isatty()
    )
    if config.tools.enabled and not model_client.supports_tools:
        notice = (
            f"tools disabled: the {model_target.provider} provider does not "
            "support them"
        )
        print(style(notice, LIGHT_GREY, color), file=diagnostic_stream)
    with (
        (session_directory / "shell.log").open(
            "a", encoding="utf-8"
        ) as shell_log,
        (session_directory / "prefix.log").open("a+b") as prefix_log,
        (session_directory / "meta.jsonl").open(
            "a", encoding="utf-8"
        ) as meta_log,
    ):
        ai_owner = ResourceOwner()
        try:
            secondary_sessions = []
            if config.compaction.enabled:
                compaction_config = config.compaction.as_dict()
            else:
                compaction_config = None
            session_options = {
                "shutdown": shutdown,
                "compaction_config": compaction_config,
                "compaction_shutdown_timeout": (
                    config.timeouts.thread_shutdown_seconds
                ),
            }
            for definition, client in secondary_clients:
                secondary_sessions.append(
                    AiSession(
                        definition["name"],
                        client,
                        secondary_histories[definition["name"]],
                        primary=False,
                        owner=ai_owner,
                        **session_options,
                    )
                )
            primary_definition = ai_definitions[0]
            if config.subagents.enabled:
                subagent_resources = SubagentResources(
                    config,
                    shutdown,
                    claude_resources.skills,
                    external_client=external_client,
                    terminal_screen=terminal_screen,
                    prompt_cache_key=prompt_cache_key,
                    recorder=recorder,
                )
            else:
                subagent_resources = None

            ai_sessions = [
                AiSession(
                    primary_definition["name"],
                    model_client,
                    history,
                    primary=True,
                    model_aliases=config.model_aliases.as_dict(),
                    tool_client=tool_client,
                    owner=ai_owner,
                    **session_options,
                    subagent_resources=subagent_resources,
                ),
                *secondary_sessions,
            ]
            if tool_client is None:
                airc = None
            else:
                airc = _open_airc(
                    session_directory,
                    config.airc,
                    diagnostic_stream,
                    color=color,
                )
            run_session(
                shell_log,
                prefix_log,
                meta_log,
                session_directory,
                ai_sessions=ai_sessions,
                quiet=(
                    arguments.quiet or restoring or arguments.prompt is not None
                ),
                color=color,
                pygments_style=config.display.pygments_style,
                release=version("clive"),
                max_tool_rounds=config.tools.max_rounds,
                max_shell_output_bytes=config.tools.max_shell_output_bytes,
                max_background_jobs=config.tools.max_background_jobs,
                startup_files=config.startup_files,
                user_config_path=config.user_config_path,
                instruction_resolver=config.instruction_resolver,
                show_waiting=config.display.waiting_indicator,
                activity_frame_seconds=config.display.activity_frame_seconds,
                waiting_config=config.display.waiting,
                terminal_screen=terminal_screen,
                terminal_state_log=terminal_state_log,
                git_root=Path.cwd(),
                completion_config=config.completion,
                redraw_journal=redraw_journal,
                airc=airc,
                pricing_catalog=pricing_catalog,
                model_providers=providers,
                quota_checker=QuotaChecker(
                    config.quotas, oauth_beta=config.anthropic.oauth_beta
                ),
                quota_provider_configs={
                    name: configuration.provider_config(config, name)
                    for name in providers
                },
                doctor=doctor,
                mcp_service=external_client,
                input_history=input_history,
                timeouts=SessionTimeouts.from_config(config.timeouts),
                initial_prompt=arguments.prompt,
                show_process=arguments.prompt is None or arguments.verbose,
                shutdown=shutdown,
                custom_commands=claude_resources.commands,
                skills=claude_resources.skills,
                paste_command=paste_command,
                copy_command=copy_command,
                paste_config=config.paste,
                response_format=response_format,
                output=None if response_format is None else diagnostic_stream,
            )
        finally:
            ai_owner.close()


def _open_airc(directory, settings, output, *, color):
    path = directory / AIRC_LOG_FILENAME
    try:
        return AircChannel(
            path,
            max_message_chars=settings.max_message_chars,
            read_limit=settings.read_limit,
        )
    except (OSError, ValueError) as error:
        log.exception("could not open AIRC channel: %s", path)
        print(
            style(
                f"AIRC unavailable ({path}): {error}. "
                "Continuing without the channel; its file was not changed.",
                LIGHT_GREY,
                color,
            ),
            file=output,
        )
        return None


def _restore_session(provider, session_directory, input_history):
    require_same_provider(
        _registered_primary_provider(session_directory),
        provider,
        owner="the resumed session",
    )
    restore_restart_history(
        session_directory, input_history, expected_provider=provider
    )


def _registry_records(session_directory):
    path = session_directory / AI_REGISTRY_FILENAME
    if not path.is_file():
        return []
    records = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(records, list):
        return []
    return [item for item in records if isinstance(item, dict)]


def _registered_primary_provider(session_directory):
    for item in _registry_records(session_directory):
        if item.get("primary") is not True:
            continue
        provider = item.get("provider")
        return provider if isinstance(provider, str) else None
    return None


def _create_jaq_environment(config):
    return JaqEnvironment(
        managed_cache_root(),
        config.json_query.jaq_version,
        install_timeout_seconds=config.json_query.install_timeout_seconds,
        lock_poll_seconds=config.timeouts.managed_lock_poll_seconds,
    )


def _create_ripgrep_environment(config):
    return RipgrepEnvironment(
        managed_cache_root(),
        config.ripgrep.version,
        install_timeout_seconds=config.ripgrep.install_timeout_seconds,
        lock_poll_seconds=config.timeouts.managed_lock_poll_seconds,
    )


def _compose_tools(
    config,
    model_client,
    session_directory,
    terminal_screen,
    shutdown,
    skills=(),
    *,
    owner,
    external_client=None,
    create_external=True,
    clipboard_tools=(),
    stderr_output=None,
    codex_store=None,
):
    if not config.tools.enabled or not model_client.supports_tools:
        return None, None, None

    def model_listing(provider, *, all, cancel):
        # Each invocation owns its catalog, including background invocations.
        return _available_models(config, provider, all=all, cancel=cancel)

    extra_tools = [ModelsTool(model_listing), *clipboard_tools]
    if stderr_output is not None:
        extra_tools.append(StderrTool(stderr_output))
    if skills:
        extra_tools.append(SkillTool(skills))
    workspace_modes = WorkspaceModes(
        Path.cwd(),
        lambda directory: _create_modes(config, directory, shutdown),
        owner=owner,
    )
    endpoints = workspace_modes.endpoints()
    extra_tools.append(
        WorktreeTool(
            Path.cwd(),
            session_directory,
            ws_command=(
                str(Path(config.worktrees.command[0]).expanduser()),
                *config.worktrees.command[1:],
            ),
            timeout_seconds=config.worktrees.timeout_seconds,
        )
    )
    proposals = LspEditProposals(
        session_directory / LSP_EDIT_PROPOSAL_DIRECTORY
    )
    extra_tools.extend(
        create_lsp_tools(
            Path.cwd(),
            endpoints,
            proposals=proposals,
            workspace_modes=workspace_modes,
        )
    )
    undo_manager = UndoManager(
        session_directory / "undo", max_bytes=config.undo.max_bytes
    )
    jaq_environment = _create_jaq_environment(config)
    ripgrep_environment = _create_ripgrep_environment(config)
    search_options = {
        "json_query_command": jaq_environment.command,
        "json_query_timeout_seconds": config.json_query.timeout_seconds,
        "ripgrep_command": ripgrep_environment.command,
        "ripgrep_timeout_seconds": config.ripgrep.timeout_seconds,
        "max_ripgrep_output_bytes": config.ripgrep.max_output_bytes,
    }
    tool_server = BuiltinToolServer(
        Path.cwd(),
        undo_manager,
        session_directory,
        shell_timeout_seconds=config.tools.shell_timeout_seconds,
        max_shell_output_bytes=config.tools.max_shell_output_bytes,
        max_read_bytes=config.tools.max_read_bytes,
        **search_options,
        terminal_screen=terminal_screen,
        extra_tools=extra_tools,
        lsp_proposals=proposals,
        lsp_intent_endpoints=endpoints,
        workspace_modes=workspace_modes,
    )
    builtin_client = ToolClient(tool_server)
    if external_client is None and create_external:
        external_client = _create_mcp_service(
            config,
            shutdown,
            workspace=Path.cwd(),
            owner=owner,
            session_directory=session_directory,
            codex_store=codex_store,
        )
    result_filter = ToolResultFilter(
        Path.cwd(),
        session_directory,
        max_json_query_output_bytes=config.json_query.max_output_bytes,
        **search_options,
    )
    return (
        CombinedToolClient(
            builtin_client,
            external_client,
            result_filter=result_filter,
            directory=tool_server.directory,
        ),
        workspace_modes,
        external_client,
    )


def _mcp_utility_clients(config):
    settings = config.mcp.utility
    provider = _create_provider(
        config,
        settings.provider,
        stream_timeout_seconds=settings.timeout_seconds,
    )
    return UtilityClientFactory(
        provider,
        model=settings.model,
        reasoning_effort=settings.reasoning_effort,
        timeout_seconds=settings.timeout_seconds,
    )


def _create_mcp_service(
    config,
    shutdown,
    *,
    workspace,
    owner,
    session_directory=None,
    cache_root=None,
    codex_store=None,
):
    root = managed_cache_root() if cache_root is None else Path(cache_root)
    root /= MCP_CATALOG_DIRECTORY
    definitions = config.mcps.as_dict()
    reserved = {OPENAI_APPS_MCP_SERVER, OPENAI_TOOLS_MCP_SERVER}
    store = CredentialStore.default() if codex_store is None else codex_store
    subscriptions, subscription_auths = _openai_subscription_servers(
        config, store
    )
    if subscriptions:
        conflict = reserved & definitions.keys()
        if conflict:
            message = f"MCP server name is reserved: {min(conflict)}"
            raise ValueError(message)
    definitions.update(subscriptions)
    account_id = (
        subscription_auths[OPENAI_APPS_MCP_SERVER][1] if subscriptions else None
    )
    summarizer = McpCatalogSummarizer(_mcp_utility_clients(config))
    caches = {}
    for name, definition in definitions.items():
        if not definition["enabled"]:
            continue
        identity = {"server": name, "configuration": definition}
        if name in subscriptions and account_id is not None:
            identity["account"] = hashlib.sha256(
                account_id.encode("utf-8")
            ).hexdigest()
        if definition["type"] == "local":
            identity["workspace"] = str(
                (Path(workspace) / definition.get("cwd", ".")).resolve()
            )
        digest = hashlib.sha256(
            json.dumps(identity, sort_keys=True).encode("utf-8")
        ).hexdigest()
        caches[name] = McpCatalogCache(
            root / f"{digest}.json",
            identity,
            summarizer,
            freshness_seconds=config.mcp.catalog.freshness_seconds,
            wait_poll_seconds=config.timeouts.managed_lock_poll_seconds,
        )
    if session_directory is None:
        index_path = None
        image_store_directory = root / "generated_images"
    else:
        index_path = Path(session_directory) / MCP_STARTUP_INDEX_FILENAME
        image_store_directory = Path(session_directory) / "generated_images"
    startup_index = None
    if index_path is not None:
        with suppress(FileNotFoundError):
            startup_index = index_path.read_text(encoding="utf-8")
    service = McpService(
        definitions,
        workspace,
        caches,
        shutdown=shutdown,
        shutdown_timeout_seconds=config.timeouts.thread_shutdown_seconds,
        oauth_config=config.mcp.oauth.as_dict(),
        protocol_version=config.mcp.protocol_version,
        timeout_seconds=config.mcp.catalog.timeout_seconds,
        subscription_auths=subscription_auths,
        image_store_directory=image_store_directory,
        startup_index=startup_index,
        owner=owner,
    )
    if index_path is not None and startup_index is None:
        descriptor = os.open(
            index_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(service.startup_index)
    return service


def _openai_subscription_servers(config, store):
    try:
        credentials = store.load()
    except OSError, ValueError, TypeError, KeyError:
        log.warning("OpenAI MCP disabled: saved Codex credentials are invalid")
        return {}, {}
    if credentials is None:
        return {}, {}
    timeout = config.mcp.openai.timeout_seconds
    oauth = config.codex.oauth
    definitions = {
        OPENAI_APPS_MCP_SERVER: {
            "type": "remote",
            "enabled": True,
            "timeout_seconds": timeout,
            "url": config.mcp.openai.apps_url,
            "headers": {
                "X-OpenAI-Product-Sku": "codex",
                "originator": config.codex.originator,
            },
        },
        OPENAI_TOOLS_MCP_SERVER: {
            "type": "local",
            "enabled": True,
            "timeout_seconds": timeout,
            "command": [
                sys.executable,
                "-m",
                "clive.tools.openai_subscription_mcp",
                "--protocol-version",
                config.mcp.openai.protocol_version,
                "--endpoint",
                config.codex.endpoint,
                "--model",
                config.codex.model,
                "--originator",
                config.codex.originator,
                "--timeout-seconds",
                str(timeout),
                "--issuer",
                oauth.issuer,
                "--client-id",
                oauth.client_id,
                "--refresh-margin-seconds",
                str(oauth.refresh_margin_seconds),
                "--lock-poll-seconds",
                str(config.timeouts.managed_lock_poll_seconds),
                "--account-id",
                credentials.account_id,
            ],
        },
    }
    auth = CodexAuth(
        store,
        oauth.as_dict(),
        lock_poll_seconds=config.timeouts.managed_lock_poll_seconds,
    )
    subscription_auths = dict.fromkeys(
        definitions, (auth, credentials.account_id)
    )
    return definitions, subscription_auths


class SubagentResources:
    def __init__(
        self,
        config,
        shutdown,
        skills,
        *,
        external_client,
        terminal_screen,
        prompt_cache_key,
        startup_message=None,
        recorder=None,
    ):
        self._config = config
        self.shutdown = shutdown
        self._skills = skills
        self._external = external_client
        self._terminal_screen = terminal_screen
        self._prompt_cache_key = prompt_cache_key
        self._startup_message = startup_message
        self._recorder = recorder
        self.settings = config.subagents
        self.compaction_config = (
            config.compaction.as_dict() if config.compaction.enabled else None
        )
        self.providers = frozenset(configuration.provider_names(config))

    def startup_message(self):
        if self._startup_message is None:
            return None
        return self._startup_message()

    def set_startup_message(self, startup_message):
        self._startup_message = startup_message

    def client(self, fork, provider, model, agent_id, *, owner):
        # A child runs its own conversation, so it needs its own provider
        # cache identity. Sharing the root identity puts every agent's
        # divergent continuation in one routing slot, where they displace
        # each other and only the common prefix survives.
        if self._prompt_cache_key is None:
            key = None
        else:
            key = f"{self._prompt_cache_key}-{agent_id}"
        if provider == fork.provider:
            return fork.client(model, prompt_cache_key=key, owner=owner)
        return _create_model_client(
            self._config,
            provider=provider,
            model=model,
            prompt_cache_key=key,
            recorder=self._recorder,
            owner=owner,
        )

    def tools(self, model, directory, access, *, owner, cancel):
        if cancel.is_cancelled:
            raise RequestCancelled
        external = None
        if access != "read_only" and self._external is not None:
            # Borrow routes, not lifetime ownership of the parent's services.
            external = self._external.snapshot()
        client, _modes, _external = _compose_tools(
            self._config,
            model,
            directory,
            self._terminal_screen,
            self.shutdown,
            self._skills,
            owner=owner,
            external_client=external,
            create_external=False,
        )
        if client is None:
            message = "subagent model does not support tools"
            raise ValueError(message)
        return client


def _create_preinstall_modes(config, root, shutdown):
    common = {
        "shutdown": shutdown,
        "reader_shutdown_timeout_seconds": (
            config.timeouts.thread_shutdown_seconds
        ),
    }
    managed = {
        **common,
        "lock_poll_seconds": config.timeouts.managed_lock_poll_seconds,
    }
    return (
        PythonMode(
            root,
            config.python.command,
            **common,
            request_timeout_seconds=config.python.request_timeout_seconds,
            servers=config.python.servers,
        ),
        TypeScriptMode(
            root,
            None,
            **managed,
            bun_version=config.typescript.bun_version,
            install_timeout_seconds=config.typescript.install_timeout_seconds,
            request_timeout_seconds=config.typescript.request_timeout_seconds,
        ),
        RustMode(
            root,
            None,
            **managed,
            analyzer_version=config.rust.analyzer_version,
            install_timeout_seconds=config.rust.install_timeout_seconds,
            request_timeout_seconds=config.rust.request_timeout_seconds,
        ),
    )


def _create_modes(config, root, shutdown):
    return (
        *_create_preinstall_modes(config, root, shutdown),
        GoMode(
            root,
            None,
            shutdown=shutdown,
            reader_shutdown_timeout_seconds=config.timeouts.thread_shutdown_seconds,
            lock_poll_seconds=config.timeouts.managed_lock_poll_seconds,
            go_version=config.go.go_version,
            gopls_version=config.go.gopls_version,
            install_timeout_seconds=config.go.install_timeout_seconds,
            request_timeout_seconds=config.go.request_timeout_seconds,
            build_progress_seconds=config.go.build_progress_seconds,
            termination_timeout_seconds=config.go.termination_timeout_seconds,
        ),
    )


def _install_tools(config, shutdown):
    started = time.monotonic()
    _create_jaq_environment(config).install()
    _create_ripgrep_environment(config).install()
    for mode in _create_preinstall_modes(config, Path.cwd(), shutdown):
        mode.pre_install()
    owner = ResourceOwner()
    try:
        client = _create_mcp_service(
            config, shutdown, workspace=Path.cwd(), owner=owner
        )
        statuses = client.wait_for_catalogs(
            config.tools.install_timeout_seconds
        )
    finally:
        owner.close()
    failed = []
    for item in statuses:
        error = item.get("catalog_error") or (
            item["error"] if item["status"] == "failed" else None
        )
        if error:
            failed.append(f"{item['name']}: {error}")
    if failed:
        details = "; ".join(failed)
        message = f"MCP startup failed: {details}"
        raise McpError(message)
    elapsed = time.monotonic() - started
    print(f"Tools installed and MCP servers loaded in {elapsed:.1f}s.")


def _configured_quota_targets(config):
    targets = []
    for name in sorted(configuration.provider_names(config)):
        targets.append((
            name,
            _provider_auth(config, name),
            configuration.provider_config(config, name),
        ))
    return tuple(targets)


def _doctor_llm_targets(config, providers, ai_definitions):
    targets = {
        (name, configuration.provider_config(config, name)["model"])
        for name in providers
    }
    targets.update(
        (definition["provider"], definition["model"])
        for definition in ai_definitions
    )
    return tuple(
        (f"{name}/{model}", providers[name], model)
        for name, model in sorted(targets)
    )


def _configured_ais(config, target):
    primary = {
        "name": config.ai.primary_name,
        "provider": target.provider,
        "model": target.model,
        "file": CONVERSATION_LOG_FILENAME,
        "primary": True,
    }
    secondary = [
        {**item, "file": f"conversation.{item['name']}.jsonl", "primary": False}
        for item in config.ai.secondary
    ]
    return [primary, *secondary]


def _prepare_ai_registry(session_directory, definitions, restarted, *, owner):
    registry_path = session_directory / AI_REGISTRY_FILENAME
    previous = {}
    if restarted:
        for item in _registry_records(session_directory):
            name = item.get("name")
            if isinstance(name, str):
                previous[name] = item
    # Validate the entire registry before opening or rewriting any history.
    for item in definitions:
        old = previous.get(item["name"])
        if old is not None:
            require_same_provider(
                old.get("provider"),
                item["provider"],
                owner=f"AI {item['name']!r}",
            )
    histories = {}
    for item in definitions:
        if item["primary"]:
            continue
        path = session_directory / item["file"]
        histories[item["name"]] = ConversationHistory(
            HistoryStore(path), owner=owner
        )
    records = [
        {field: item[field] for field in _REGISTRY_FIELDS}
        for item in definitions
    ]
    registry_path.write_text(
        json.dumps(records, indent=2) + "\n", encoding="utf-8"
    )
    return histories


def _create_model_client(
    config,
    *,
    provider,
    model,
    system_prompt=None,
    prompt_cache_key,
    recorder,
    owner,
):
    system_prompt = (
        config.system_prompt if system_prompt is None else system_prompt
    )
    return _create_provider(
        config,
        provider,
        prompt_cache_key=prompt_cache_key,
        recorder=recorder,
        catalog_fallback=model,
    ).client(model=model, system_prompt=system_prompt, owner=owner)


def _create_provider(
    config,
    provider,
    *,
    catalog=None,
    prompt_cache_key=None,
    recorder=None,
    stream_timeout_seconds=None,
    catalog_fallback=None,
):
    retry_delays_seconds = config.http.retry_delays_seconds
    if stream_timeout_seconds is None:
        stream_timeout_seconds = config.http.stream_socket_timeout_seconds
    provider_config = configuration.provider_config(config, provider)
    builtin = configuration.is_builtin_provider(config, provider)
    catalog_name = provider
    if not builtin:
        configured_catalog = provider_config.get("catalog")
        if configured_catalog:
            catalog_name = configured_catalog
    if builtin:
        fallback = None
    elif catalog_fallback is None:
        fallback = provider_config["model"]
    else:
        fallback = catalog_fallback
    if catalog is None:
        catalog = ModelCatalog(
            config.models.catalog_url,
            config.models.request_timeout_seconds,
            provider_aliases=config.models.provider_aliases.as_dict(),
            cancel=Cancellation(),
        )

    def list_models():
        return catalog.models(catalog_name, fallback)

    def effort_options(model):
        protocol = None if builtin else provider_config["protocol"]
        try:
            options = supported_efforts(provider, model, protocol=protocol)
        except ValueError:
            metadata = catalog.model(catalog_name, model)
            options = supported_efforts(
                provider, model, protocol=protocol, metadata=metadata
            )
        if provider == ANTHROPIC_PROVIDER:
            if anthropic_thinking_mode(model) == "budget":
                return ()
            if requires_between_tools_for_none(model):
                return tuple(level for level in options if level != "none")
        return options

    transport = {
        "retry_delays_seconds": retry_delays_seconds,
        "timeout_seconds": stream_timeout_seconds,
        "recorder": recorder,
        "transport_options": config.transport.as_dict(),
    }

    context_windows = config.models.context_windows.as_dict()

    def resolve_context_window(model_provider, model):
        if model_provider != provider:
            message = (
                f"context window resolver for {provider} received "
                f"{model_provider}/{model}"
            )
            raise ValueError(message)
        base_model = ModelCatalog.base_model(model_provider, model)
        key = f"{model_provider}/{base_model}"
        if key in context_windows:
            return context_windows[key]
        if catalog_name == model_provider:
            return catalog.context_window(model_provider, model)
        return catalog.context_window(
            model_provider, model, catalog_provider=catalog_name
        )

    def provider_for(build, models=None):
        return Provider(
            build,
            list_models if models is None else models,
            prompt_cache_key=prompt_cache_key,
            context_window=resolve_context_window,
            effort_options=effort_options,
        )

    def general_provider(auth, settings, models=None):
        return provider_for(
            lambda model, prompt, cache_key: GeneralProvider(
                auth,
                _model_config(settings, model),
                prompt,
                cache_key,
                provider=provider,
                **transport,
            ),
            models,
        )

    def anthropic_provider(auth, settings, *, subscription=False):
        def build(model, prompt, _cache_key):
            client = None
            if subscription:
                client = claude_subscription_client(
                    config.anthropic, auth, **transport
                )
            return Anthropic(
                auth,
                _model_config(settings, model),
                prompt,
                provider=provider,
                client=client,
                api_version=config.anthropic.api_version,
                thinking_budgets=config.anthropic.thinking_budgets.as_dict(),
                **transport,
            )

        return provider_for(build)

    auth = _provider_auth(config, provider)
    if provider == ANTHROPIC_PROVIDER:
        return anthropic_provider(
            auth,
            config.anthropic,
            subscription=config.anthropic.authentication == "subscription",
        )
    if provider == XAI_PROVIDER and builtin:
        endpoint_path = urllib.parse.urlsplit(config.xai.endpoint).path
        if endpoint_path.rstrip("/").endswith("/chat/completions"):
            protocol = "openai-chat"
        else:
            protocol = "openai-responses"
        return general_provider(
            auth,
            configuration.ConfigView({
                **config.xai.as_dict(),
                "protocol": protocol,
                "headers": {},
            }),
        )
    if provider == META_PROVIDER and builtin:

        def meta_models():
            # The shared catalog lags Meta account entitlements, so an
            # authenticated account lists models from its own server.
            if not auth.is_authenticated:
                return list_models()
            try:
                return _meta_server_models(
                    auth,
                    config.meta.endpoint,
                    config.models.request_timeout_seconds,
                    cancel=catalog.cancel,
                )
            except NotAuthenticated:
                return list_models()

        return general_provider(
            auth,
            configuration.ConfigView({
                **config.meta.as_dict(),
                "protocol": "openai-responses",
                "headers": {},
            }),
            meta_models,
        )
    if not builtin:
        general = config.providers[provider]
        if general["protocol"] == "anthropic":
            return anthropic_provider(auth, general)
        return general_provider(auth, general)
    return provider_for(
        lambda model, prompt, cache_key: Codex(
            auth,
            _model_config(config.codex, model),
            prompt,
            cache_key,
            **transport,
        )
    )


def _provider_auth(config, provider):
    if not configuration.is_builtin_provider(config, provider):
        settings = config.providers[provider]
        return ApiKeyAuth(
            provider,
            settings["api_key_env"],
            settings["api_key_file"],
            settings["headers"].as_dict(),
            settings["api_key_json_path"],
            api_key=settings["api_key"],
        )
    if provider == ANTHROPIC_PROVIDER:
        if config.anthropic.authentication == "subscription":
            return ClaudeSubscriptionAuth(
                ClaudeCredentialStore.default(),
                config.anthropic.oauth.as_dict(),
            )
        return AnthropicAuth(os.environ.get("ANTHROPIC_API_KEY"))
    if provider == META_PROVIDER:
        if config.meta.authentication == "subscription":
            return MetaAuth(
                MetaCredentialStore.default(), config.meta.oauth.as_dict()
            )
        return ApiKeyAuth(provider, ("META_API_KEY", "META_MODEL_API_KEY"), "")
    if provider == XAI_PROVIDER:
        if config.xai.authentication == "subscription":
            return XaiAuth(
                XaiCredentialStore.default(), config.xai.oauth.as_dict()
            )
        return ApiKeyAuth(provider, ("XAI_API_KEY",), "")
    return CodexAuth(
        CredentialStore.default(),
        config.codex.oauth.as_dict(),
        lock_poll_seconds=config.timeouts.managed_lock_poll_seconds,
    )


def _meta_server_models(auth, endpoint, timeout, *, cancel, opener=None):
    base, separator, _ = endpoint.rpartition("/")
    if not separator or not base:
        message = f"Meta model list endpoint is invalid: {endpoint!r}"
        raise ValueError(message)
    request = urllib.request.Request(
        f"{base}/models",
        headers={
            "Authorization": f"Bearer {auth.valid_api_key()}",
            "Accept": "application/json",
            "User-Agent": "clive models",
        },
        method="GET",
    )
    with (
        interruptible_http(cancel, opener=opener) as open_request,
        external_http_response(
            request, timeout=timeout, opener=open_request
        ) as response,
    ):
        payload = json.load(response)
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        message = "Meta model list response has no data array"
        raise ValueError(message)
    models = []
    for item in data:
        model = item.get("id") if isinstance(item, dict) else None
        if not isinstance(model, str) or not model:
            message = "Meta model list entry has no model id"
            raise ValueError(message)
        models.append(model)
    return tuple(models)


def _model_config(config, model):
    return configuration.ConfigView({
        **config.as_dict(),
        "model": config["model"] if model is None else model,
    })


def create_session_directory(session_root):
    session_root.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime(SESSION_TIMESTAMP_FORMAT)
    while True:
        name = f"{timestamp}_{random_id()}_session"
        session_directory = session_root / name
        try:
            session_directory.mkdir()
        except FileExistsError:
            continue
        return session_directory


def _find_session_directory(session_root, code):
    code = code.lower()
    if not 1 <= len(code) <= ID_LENGTH or any(
        character not in ID_ALPHABET for character in code
    ):
        message = "resume code must use 1 to 8 session-ID letters"
        raise ValueError(message)
    matches = []
    if session_root.is_dir():
        for path in session_root.iterdir():
            identifier = session_id(path.name)
            if (
                path.is_dir()
                and identifier is not None
                and identifier.startswith(code)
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
    identifier = session_id(session_directory.name)
    if identifier is None:
        message = f"invalid session directory name: {session_directory.name}"
        raise ValueError(message)
    return identifier


def _resume_command(arguments, code):
    return shlex.join([*_without_resume(arguments), "-r", code])


def _without_resume(arguments):
    command = []
    remaining = iter(arguments)
    for argument in remaining:
        if argument in {"-r", "--resume"}:
            next(remaining, None)  # Drop the option's value too.
        elif not argument.startswith("--resume="):
            command.append(argument)
    return command


def _restart_process(
    session_directory,
    provider,
    input_history,
    *,
    repaint=False,
    lock_descriptor,
):
    environment = dict(os.environ)
    environment.pop(_RESTART_REPAINT_ENV, None)
    environment[_RESTARTED_ENV] = "1"
    if repaint:
        environment[_RESTART_REPAINT_ENV] = "1"
    save_restart_history(session_directory, provider, input_history)
    environment[_RESTART_SESSION_ENV] = str(session_directory)
    os.set_inheritable(lock_descriptor, True)  # noqa: FBT003
    environment[_SESSION_LOCK_ENV] = str(lock_descriptor)
    os.execvpe(sys.argv[0], sys.argv, environment)


__all__ = ["create_session_directory", "main"]
