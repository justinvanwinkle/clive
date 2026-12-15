import argparse
import io
import json
import logging
import math
import shlex
import sys
import threading
import webbrowser
from collections import deque
from contextlib import ExitStack
from contextlib import nullcontext
from http.client import HTTPException
from pathlib import Path
from xml.sax.saxutils import escape

from clive.auth import AuthenticationUnavailable
from clive.auth import NotAuthenticated
from clive.completion import CompletionMetadata
from clive.completion import default_engine
from clive.completion import ProjectFiles
from clive.constants import AI_REGISTRY_FILENAME
from clive.constants import ALREADY_STREAMED
from clive.constants import BACKGROUND_TOOL_FIELD
from clive.constants import COMMAND_HELP
from clive.constants import CONVERSATION_LOG_FILENAME
from clive.constants import CYAN
from clive.constants import DIRECTORY_STATE_DIRECTORY
from clive.constants import DIRECTORY_STATE_FILENAME
from clive.constants import GREEN
from clive.constants import HELP_LINES
from clive.constants import INSTRUCTION_SNAPSHOT_DIRECTORY
from clive.constants import LIGHT_GREY
from clive.constants import PARALLEL_TOOL_ALIAS
from clive.constants import PREFIX_LOG_FILENAME
from clive.constants import RETENTION_DECISION_MIN_TOKENS
from clive.constants import RETENTION_REQUIRED_FIELD
from clive.constants import RETENTION_TOOL_NAME
from clive.constants import SECONDARY_STYLE
from clive.directories import directory_tools
from clive.directories import DirectoryState
from clive.directories import DirectoryTool
from clive.git_status import modified_file_count
from clive.models import list_models
from clive.paths import managed_tools_root
from clive.providers.http import Cancellation
from clive.providers.http import HttpError
from clive.providers.http import RequestCancelled
from clive.providers.stream import check_cancelled
from clive.providers.stream import consume_stream
from clive.quotas import quota_status_lines
from clive.session.airc import airc_message
from clive.session.airc import airc_presentation
from clive.session.airc import AircTool
from clive.session.background import AckTool
from clive.session.background import BackgroundWork
from clive.session.background import KillTool
from clive.session.background import PsTool
from clive.session.compaction import BackgroundCompaction
from clive.session.compaction import estimate_tokens
from clive.session.conversation import ConversationHistory
from clive.session.exchange import consume_response
from clive.session.exchange import prepare_exchange
from clive.session.goals import GoalSession
from clive.session.history import append_interaction
from clive.session.history import append_prefix_fragment
from clive.session.history import message_item
from clive.session.history import require_same_provider
from clive.session.info import CompactionHistory
from clive.session.info import SessionInfo
from clive.session.info import SessionInfoTool
from clive.session.input_content import submitted_content
from clive.session.instructions import InstructionContext
from clive.session.journal import HistoryStore
from clive.session.multicall import expand_multicalls
from clive.session.multicall import parallel_definition
from clive.session.ownership import ResourceOwner
from clive.session.path_display import PathDisplay
from clive.session.rendering import command_output_message
from clive.session.rendering import command_output_reference
from clive.session.rendering import display_xml
from clive.session.rendering import format_skills
from clive.session.rendering import mark_local_presentation
from clive.session.rendering import output_item_fragment
from clive.session.rendering import print_header
from clive.session.rendering import prompt
from clive.session.rendering import replay_transcript
from clive.session.rendering import ResponsePresentation
from clive.session.rendering import startup_files_display_message
from clive.session.rendering import startup_files_message
from clive.session.rendering import style
from clive.session.rendering import tool_call_display_message
from clive.session.rendering import tool_call_message
from clive.session.rendering import tool_presentation_journal_message
from clive.session.rendering import tool_result_display
from clive.session.subagents import SubagentTool
from clive.session.subagents import ToolRoundBudget
from clive.session.tool_retention import record_retention
from clive.session.tool_retention import retention_reminder
from clive.session.tool_retention import RetentionTool
from clive.session.usage import UsageLedger
from clive.terminal.carpet import WaitIndicator
from clive.terminal.input import InputStopped
from clive.terminal.input import raw_terminal_input
from clive.terminal.input import TerminalEditor
from clive.terminal.input import TerminalRenderer
from clive.terminal.output import PlainSessionOutput
from clive.tokens import estimate_text_tokens
from clive.tools.arguments import offered_tool_definition
from clive.tools.arguments import split_tool_input
from clive.tools.arguments import ToolInputError
from clive.tools.catalog import StaticToolClient
from clive.tools.catalog import ToolEntry
from clive.tools.execution import ToolWork
from clive.tools.failure import describe_failure
from clive.tools.goal import UpdateGoalTool
from clive.tools.result import ToolResult
from clive.tools.shell import run_shell_command
from clive.tools.tool import prepare_tool_result
from clive.tools.tool import safe_display_text
from clive.worker_thread import InterruptibleThread
from clive.worker_thread import shutdown_step

log = logging.getLogger(__name__)
COMMAND_NAMES = frozenset(name for name, _description in COMMAND_HELP)


class RestartRequested(Exception):
    def __init__(self, *, repaint=False):
        super().__init__()
        self.repaint = repaint


class NewSessionRequested(Exception):
    pass


class BackgroundReady:
    def __init__(self, ai_names):
        self.ai_names = ai_names


class SessionWorker(InterruptibleThread):
    """Own interactive session execution and its input handoff."""

    def __init__(
        self, renderer, run_session, shutdown, *, shutdown_timeout_seconds
    ):
        super().__init__(
            "session-worker",
            shutdown,
            shutdown_timeout_seconds=shutdown_timeout_seconds,
        )
        self._renderer = renderer
        self._run_session = run_session
        self._inputs = deque()
        self._selecting = False
        self._background_activity = None
        self._deferred_background = False
        self._ready = threading.Event()
        self._reached_input = threading.Event()
        self._working = False
        self._mailbox = threading.Condition(threading.Lock())
        self._cancel = Cancellation()
        self._shell_cancel = Cancellation()
        self._end_input = object()
        self._new_input = object()
        self._background_input = object()
        self._background_names = set()
        self._background_queued = False
        self._outcome = None
        self._turn = None
        self._renderer.wait_for(self)

    def work(self):
        try:
            self._run_session(self.read_line, self._cancel, self._shell_cancel)
        except (RestartRequested, NewSessionRequested) as outcome:
            self._outcome = outcome

    def interrupt(self, resource):
        resource.cancel()

    def prepare_stop(self):
        with self._mailbox:
            self._enqueue(self._end_input)

    def released(self):
        with self._mailbox:
            self._finish_turn()
        self._ready.set()

    def wait_ready(self, timeout):
        if not self._ready.wait(timeout):
            return False
        return self._reached_input.is_set()

    def is_complete(self):
        return self.wait_finished(0)

    def observe_background(self, has_pending):
        with self._mailbox:
            self._background_activity = has_pending

    def activity_status(self):
        with self._mailbox:
            has_pending = self._background_activity
            waiting = self._selecting and not self._has_submissions()
            has_work = self._working
        # Queries run outside the submission lock. The renderer can query while
        # the worker waits for the renderer to commit an input submission.
        if has_pending is not None and has_pending():
            return "working"
        if self.is_complete():
            return "idle"
        if waiting:
            return "waiting"
        return "working" if has_work else "idle"

    def outcome(self):
        return self._outcome

    def abandon_request(self):
        """Report whether there was work in flight to abandon."""
        with self._mailbox:
            if not self._working or self._turn is None:
                return False
            scope, _resources = self._turn
            scope.cancel()
            self._mailbox.notify_all()
            return True

    def read_line(self, _prompt_text):
        self._begin_turn()
        with self._mailbox:
            if self._deferred_background:
                self._deferred_background = False
                item = (self._background_input, None)
            else:
                self._mailbox.wait_for(lambda: self._inputs)
                item = self._inputs.popleft()
        return self._consume_input(item)

    def read_selection(self, _prompt_text):
        # A submenu belongs to the current command. Do not reset its scope or
        # cancellation state as an ordinary top-level read would do.
        with self._mailbox:
            self._selecting = True
            self._mailbox.notify_all()
            try:
                while not self._inputs and not self._cancel.is_cancelled:
                    self._mailbox.wait()
                if self._cancel.is_cancelled:
                    raise KeyboardInterrupt
                item = self._inputs.popleft()
            finally:
                self._selecting = False
            if item[0] is self._background_input:
                self._deferred_background = True
                return None
        return self._consume_input(item)

    def _consume_input(self, item):
        control, submission = item
        if self.is_stopping():
            raise EOFError
        if control is self._end_input:
            raise EOFError
        if isinstance(control, RestartRequested):
            raise control
        if control is self._new_input:
            raise NewSessionRequested
        if control is self._background_input:
            with self._mailbox:
                ai_names = tuple(sorted(self._background_names))
                self._background_names.clear()
                self._background_queued = False
            return BackgroundReady(ai_names)
        assert submission is not None
        self._renderer.commit_submission(submission)
        return submission.text

    def input_waiting(self):
        with self._mailbox:
            return bool(self._inputs) or self._deferred_background

    def take_pending(self, message):
        """Take the eligible input prefix without interrupting active work.

        Called only by the session thread. A command, control event, or input
        for another AI stays ahead of later submissions in the normal loop.
        """
        selected = []
        with self._mailbox:
            if self.is_stopping() or self._cancel.is_cancelled:
                return []
            while self._inputs:
                control, submission = self._inputs[0]
                if control is self._background_input:
                    self._deferred_background = True
                    self._inputs.popleft()
                    continue
                if submission is None:
                    break
                text = message(submission.text)
                if text is None:
                    break
                self._inputs.popleft()
                selected.append((submission, text))
        for submission, _ in selected:
            self._renderer.commit_submission(submission)
        return [text for _, text in selected]

    def submit(self, submission):
        with self._mailbox:
            if self.is_stopping():
                message = "session worker is stopping"
                raise ValueError(message)
            self._working = True
            self._enqueue(submission=submission)

    def request_eof(self):
        with self._mailbox:
            if self._turn is not None:
                scope, _resources = self._turn
                scope.cancel()
            self._enqueue(self._end_input)

    def request_new_session(self):
        self._put_control(self._new_input)

    def request_restart(self, *, repaint):
        self._put_control(RestartRequested(repaint=repaint))

    def background_completed(self, ai_name):
        with self._mailbox:
            if self.is_stopping():
                return
            self._background_names.add(ai_name)
            if self._background_queued:
                return
            self._background_queued = True
            self._working = True
            self._enqueue(self._background_input)

    def _put_control(self, signal):
        with self._mailbox:
            if self.is_stopping():
                message = "session worker is stopping"
                raise ValueError(message)
            self._enqueue(signal)

    def _enqueue(self, control=None, *, submission=None):
        self._inputs.append((control, submission))
        self._mailbox.notify_all()

    def _has_submissions(self):
        return any(submission is not None for _, submission in self._inputs)

    def _finish_turn(self):
        turn = self._turn
        if turn is None:
            return
        self._turn = None
        scope, resources = turn
        resources.close()
        self.end_work(scope)

    def _begin_turn(self):
        with self._mailbox:
            self._finish_turn()
            self._working = self._background_queued or self._has_submissions()
            if self.is_stopping():
                raise EOFError
            self._cancel.reset()
            self._shell_cancel.reset()
            scope = self.begin_work()
            resources = ExitStack()
            try:
                resources.enter_context(scope.blocking_on(self._cancel))
                resources.enter_context(scope.blocking_on(self._shell_cancel))
            except BaseException:
                resources.close()
                self.end_work(scope)
                raise
            self._turn = (scope, resources)
            self._reached_input.set()
            self._ready.set()


class SessionArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        text = f"{self.prog}: error: {message}"
        raise ValueError(text)


def _restart_repaint(line):
    stripped = line.strip()
    if not stripped or stripped.split(maxsplit=1)[0] != "/restart":
        return None
    try:
        arguments = shlex.split(stripped)
    except ValueError as error:
        message = f"/restart: error: {error}"
        raise ValueError(message) from error
    parser = SessionArgumentParser(
        prog="/restart", add_help=False, allow_abbrev=False
    )
    parser.add_argument("--repaint", action="store_true")
    return parser.parse_args(arguments[1:]).repaint


class AiSession:
    """Manage one AI's background work using its client and conversation."""

    def __init__(
        self,
        name,
        model_client,
        history,
        *,
        primary,
        tool_client=None,
        shutdown=None,
        compaction_config=None,
        compaction_shutdown_timeout=None,
        subagent_resources=None,
        model_aliases=None,
        directory_state=None,
        owner,
    ):
        self.name = name
        self.model_client = model_client
        self.history = history
        self.primary = primary
        self.tool_client = tool_client
        self.subagent_resources = subagent_resources
        self._model_aliases = dict(model_aliases or {})
        self.subagent_tool = None
        self.airc = None
        self.instruction_context = None
        self._completion_metadata = None
        self.directories = directory_state
        self._shutdown = shutdown
        self._compaction_config = compaction_config
        self._compaction_shutdown_timeout = compaction_shutdown_timeout
        self._compaction_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self.compaction = self._new_compaction(model_client)
        self._forget_last_request()
        self._compaction_history = None
        try:
            owner.add(self)
        except BaseException:
            self.close()
            raise

    @property
    def conversation_filename(self):
        if self.primary:
            return CONVERSATION_LOG_FILENAME
        return f"conversation.{self.name}.jsonl"

    def ensure_directories(self, *, path=None):
        if self.directories is None:
            self.directories = DirectoryState(Path.cwd(), path=path)
        return self.directories

    def _forget_last_request(self):
        with self._request_lock:
            self._last_measurement = (None, None)

    def last_measurement(self):
        with self._request_lock:
            return self._last_measurement

    def set_reasoning_effort(self, effort):
        self.model_client.set_reasoning_effort(effort)
        self._forget_last_request()

    def _new_compaction(self, model_client):
        config = self._compaction_config
        if config is None:
            return None
        return BackgroundCompaction(
            model_client.compaction_client(),
            self.history,
            config,
            self._shutdown,
            self._compaction_shutdown_timeout,
        )

    def has_pending_compaction(self):
        with self._compaction_lock:
            compaction = self.compaction
        return compaction is not None and compaction.has_pending()

    def attach_completion(self, metadata):
        self._completion_metadata = metadata
        metadata.select(self.model_client)

    def set_model(self, value):
        """Switch at an idle turn boundary, retaining the session's owners."""
        value = self._model_aliases.get(value, value)
        provider, separator, model = value.partition("/")
        if not separator:
            provider, model = self.model_client.provider, value
        if not provider or not model.strip():
            message = "qualified model must use PROVIDER/MODEL"
            raise ValueError(message)
        require_same_provider(
            self.model_client.provider, provider, owner=f"AI {self.name!r}"
        )
        # A background request must finish with its original model and budget.
        # Do not install its result after a switch to a smaller model.
        if self.compaction is not None:
            self.compaction.close()
        try:
            self.model_client.set_model(model)
            if self._completion_metadata is not None:
                self._completion_metadata.select(self.model_client)
        finally:
            compaction = self._new_compaction(self.model_client)
            with self._compaction_lock:
                self.compaction = compaction
        self._forget_last_request()

    def set_compaction_history(self, history):
        self._compaction_history = history

    def install_compaction(self, cancel):
        if self.compaction is None:
            return None
        result = self.compaction.install(cancel)
        self._rebase_instructions(result)
        if self._compaction_history is not None:
            self._compaction_history.record(self.name, "automatic", result)
        return result

    def record_exchange(self, exchange, input_tokens, runtime_items):
        with self._request_lock:
            self._last_measurement = (exchange, input_tokens)
        if input_tokens is None or self.compaction is None:
            return False
        return self.compaction.start(
            exchange.items, input_tokens, self._fixed_runtime(runtime_items)
        )

    def _fixed_runtime(self, runtime_items):
        context = self.instruction_context
        if context is None or context.delivered_report is None:
            return runtime_items
        return (
            *runtime_items,
            message_item("developer", context.delivered_report),
        )

    def compact_now(self, runtime_items, cancel, progress=None):
        if self.compaction is None:
            return {"error": "compaction is disabled"}
        runtime_items = self._fixed_runtime(runtime_items)
        exchange, input_tokens = self.last_measurement()
        if exchange is None:
            request_items = [*runtime_items, *self.history.items()]
        else:
            request_items = exchange.items
        if input_tokens is None:
            input_tokens = estimate_tokens(request_items)
        result = self.compaction.compact(
            request_items, input_tokens, runtime_items, cancel, progress
        )
        self._rebase_instructions(result)
        if self._compaction_history is not None:
            self._compaction_history.record(self.name, "manual", result)
        return result

    def compact_automatic_now(self, request_items, input_tokens, cancel):
        if self.compaction is None:
            return None
        result = self.compaction.compact_if_needed(
            request_items, input_tokens, self._fixed_runtime(()), cancel
        )
        if result is None:
            return None
        self._rebase_instructions(result)
        if self._compaction_history is not None:
            self._compaction_history.record(self.name, "automatic", result)
        return result

    def _rebase_instructions(self, result):
        if (
            result is not None
            and "summary" in result
            and self.instruction_context is not None
        ):
            self.instruction_context.rebase()

    def close(self):
        with shutdown_step(f"AI session {self.name}"):
            try:
                if self.subagent_tool is not None:
                    self.subagent_tool.close()
            finally:
                try:
                    if self.compaction is not None:
                        self.compaction.close()
                finally:
                    if self.airc is not None:
                        self.airc.close()


class SessionTimeouts:
    def __init__(
        self,
        thread_shutdown_seconds=5,
        worker_startup_seconds=30,
        input_poll_seconds=0.05,
        escape_sequence_seconds=0.03,
        git_status_seconds=1,
        cache_upgrade_seconds=270,
    ):
        self.thread_shutdown_seconds = thread_shutdown_seconds
        self.worker_startup_seconds = worker_startup_seconds
        self.input_poll_seconds = input_poll_seconds
        self.escape_sequence_seconds = escape_sequence_seconds
        self.git_status_seconds = git_status_seconds
        self.cache_upgrade_seconds = cache_upgrade_seconds

    @classmethod
    def from_config(cls, config):
        return cls(
            thread_shutdown_seconds=config.thread_shutdown_seconds,
            worker_startup_seconds=config.worker_startup_seconds,
            input_poll_seconds=config.input_poll_seconds,
            escape_sequence_seconds=config.escape_sequence_seconds,
            git_status_seconds=config.git_status_seconds,
            cache_upgrade_seconds=config.cache_upgrade_seconds,
        )


class CacheUpgrader:
    """Probes Anthropic with 1h TTL after idle to upgrade prompt cache."""

    def __init__(self, ai_sessions, timeouts, shutdown):
        self._ai_sessions = ai_sessions
        self._delay_seconds = timeouts.cache_upgrade_seconds
        self._shutdown = shutdown
        self._lock = threading.RLock()
        self._timer = None
        self._cancel = None
        self._inflight_probes = 0

    def arm(self):
        with self._lock:
            self._disarm_locked()
            if (
                self._delay_seconds is None
                or self._delay_seconds <= 0
                or (
                    self._shutdown is not None and self._shutdown.is_beginning()
                )
            ):
                return
            if not self._eligible_ais():
                return
            cancel = Cancellation()
            self._cancel = cancel
            timer = threading.Timer(
                self._delay_seconds, self._on_timeout, args=(cancel,)
            )
            timer.daemon = True
            self._timer = timer
            timer.start()

    def disarm(self):
        with self._lock:
            self._disarm_locked()

    def _disarm_locked(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._cancel is not None:
            self._cancel.cancel()
            self._cancel = None

    def close(self):
        self.disarm()

    def has_pending(self):
        with self._lock:
            return self._inflight_probes > 0

    def _eligible_ais(self):
        eligible = []
        for ai in self._ai_sessions:
            exchange, _ = ai.last_measurement()
            if (
                exchange is not None
                and exchange.items
                and ai.model_client.supports_cache_upgrade
            ):
                eligible.append((ai, exchange))
        return eligible

    def _on_timeout(self, cancel):
        with self._lock:
            if self._cancel is not cancel or (
                self._shutdown is not None and self._shutdown.is_beginning()
            ):
                return
            ais = self._eligible_ais()
            self._inflight_probes += 1
        try:
            for ai, exchange in ais:
                if cancel.is_cancelled:
                    break
                self._probe_ai(ai, exchange, cancel)
        finally:
            with self._lock:
                self._inflight_probes -= 1

    def _probe_ai(self, ai, exchange, cancel):
        try:
            log.info("sending idle cache upgrade probe for ai=%s", ai.name)
            stream = exchange.cache_probe(cancel)
            consume_stream(stream, check=lambda: check_cancelled(cancel))
            log.info("idle cache upgrade probe completed for ai=%s", ai.name)
        except RequestCancelled:
            log.debug("idle cache upgrade probe cancelled for ai=%s", ai.name)
        except Exception as error:
            log.warning(
                "idle cache upgrade probe failed for ai=%s: %s", ai.name, error
            )


def _begin_waiting(output, git_root, timeouts):
    if not output.supports_waiting:
        return
    modified = modified_file_count(git_root, timeouts.git_status_seconds)
    speed = math.log(modified) + 1 if modified else 1
    output.begin_waiting(speed)


class SessionAis:
    """Validate one set of AIs for both terminal setup and turn routing."""

    def __init__(self, ai_sessions):
        self.ai_sessions = tuple(ai_sessions)
        self.by_name = {ai.name: ai for ai in self.ai_sessions}
        if len(self.by_name) != len(self.ai_sessions):
            message = "AI session names must be unique"
            raise ValueError(message)
        primary_ais = [ai for ai in self.ai_sessions if ai.primary]
        if len(primary_ais) != 1:
            message = "exactly one AI session must be primary"
            raise ValueError(message)
        self.primary = primary_ais[0]


def run_session(
    shell_log,
    prefix_log,
    meta_log,
    session_directory,
    *,
    ai_sessions,
    timeouts,
    output=None,
    shutdown,
    input_history,
    initial_prompt=None,
    show_waiting=True,
    waiting_config=None,
    redraw_journal=False,
    terminal_state_log=None,
    **options,
):
    ais = SessionAis(ai_sessions)
    # The remaining options are _run_session_loop's keyword parameters.
    stream = sys.stdout if output is None else output
    options["input_history"] = input_history
    options["custom_commands"] = options.get("custom_commands") or {}
    options.setdefault("pygments_style", None)
    options["shutdown"] = shutdown
    runner = _run_session_loop
    if initial_prompt is not None:
        prompts = iter((initial_prompt,))

        def read_prompt(_prompt_text):
            try:
                return next(prompts)
            except StopIteration:
                raise EOFError from None

        options["read_line"] = read_prompt
        options["one_shot"] = True
        options["wait_for_background"] = True
    elif (
        not isinstance(stream, PlainSessionOutput)
        and sys.stdin.isatty()
        and stream.isatty()
    ):
        runner = _run_interactive_session
        # Only the interactive renderer can draw a waiting strip.
        options.update(
            stream=stream,
            show_waiting=show_waiting,
            waiting_config=waiting_config,
            redraw_journal=redraw_journal,
            terminal_state_log=terminal_state_log,
        )
    if runner is _run_session_loop:
        if "cancel" not in options:
            options["cancel"] = Cancellation()
        if "shell_cancel" not in options:
            options["shell_cancel"] = Cancellation()
        options.pop("completion_config", None)
        options.pop("terminal_screen", None)
        options.pop("activity_frame_seconds", None)
        if isinstance(stream, PlainSessionOutput):
            options["output"] = stream
        else:
            options["output"] = PlainSessionOutput(stream)
    log.info(
        "session loop starting interactive=%s",
        runner is _run_interactive_session,
    )
    return runner(
        shell_log,
        prefix_log,
        meta_log,
        session_directory,
        ais=ais,
        timeouts=timeouts,
        **options,
    )


def _run_interactive_session(
    shell_log,
    prefix_log,
    meta_log,
    session_directory,
    *,
    ais,
    stream,
    shutdown,
    timeouts,
    show_waiting,
    waiting_config,
    redraw_journal,
    terminal_state_log,
    activity_frame_seconds,
    completion_config,
    paste_config=None,
    terminal_screen,
    **options,
):
    waiting = None
    primary_ai = ais.primary

    completion_help = tuple(
        (f"%{name}", command.description)
        for name, command in sorted(options["custom_commands"].items())
    )
    project_files = ProjectFiles(
        options["git_root"],
        max_files=completion_config.max_entries,
        timeout_seconds=completion_config.git_timeout_seconds,
        shutdown=shutdown,
        shutdown_timeout_seconds=timeouts.thread_shutdown_seconds,
    )
    metadata = CompletionMetadata(
        shutdown,
        shutdown_timeout_seconds=timeouts.thread_shutdown_seconds,
        retry_seconds=completion_config.metadata_retry_seconds,
    )
    primary_ai.attach_completion(metadata)
    completion_workers = (project_files, metadata)
    completion_engine = default_engine(
        completion_help, project_files=project_files, metadata=metadata
    )
    if show_waiting and options["color"]:
        # The strip is drawn entirely in background color, so it has no
        # meaning without color and is simply not drawn.
        waiting = WaitIndicator(waiting_config)

    def replay_journal(stream):
        tool_client = primary_ai.tool_client
        tool_resolver = None if tool_client is None else tool_client.find_tool
        replay_transcript(
            session_directory / "prefix.log",
            options["color"],
            options["pygments_style"],
            stream,
            tool_resolver=tool_resolver,
        )

    renderer = TerminalRenderer(
        stream=stream,
        terminal_screen=terminal_screen,
        waiting=waiting,
        journal_replay=replay_journal,
        shutdown=shutdown,
        operation_timeout_seconds=timeouts.thread_shutdown_seconds,
    )

    def run_worker(read_line, cancel, shell_cancel):
        _run_session_loop(
            shell_log,
            prefix_log,
            meta_log,
            session_directory,
            ais=ais,
            **options,
            read_line=read_line,
            read_selection=worker.read_selection,
            record_history=False,
            cancel=cancel,
            shell_cancel=shell_cancel,
            timeouts=timeouts,
            shutdown=shutdown,
            background_notify=worker.background_completed,
            observe_background=worker.observe_background,
            take_pending_input=worker.take_pending,
            input_waiting=worker.input_waiting,
            output=renderer,
        )

    worker = SessionWorker(
        renderer,
        run_worker,
        shutdown,
        shutdown_timeout_seconds=timeouts.thread_shutdown_seconds,
    )
    renderer.configure_activity(worker.activity_status, activity_frame_seconds)

    def capture_before_restore():
        if terminal_state_log is not None:
            terminal_state_log.capture("exit-before-restore")

    with raw_terminal_input(
        before_restore=capture_before_restore
    ) as terminal_input:
        try:
            renderer.start()
            if redraw_journal:
                renderer.redraw_journal()
            for completion_worker in completion_workers:
                completion_worker.start()
            worker.start()
            became_ready = worker.wait_ready(timeouts.worker_startup_seconds)
            if not became_ready and not worker.is_complete():
                message = "session worker did not become ready before timeout"
                raise TimeoutError(message)
            worker.raise_if_failed()
            renderer.flush()
            while not worker.is_complete():
                try:
                    submission = TerminalEditor(
                        prompt(options["color"]),
                        renderer=renderer,
                        stop=worker.finished_event,
                        terminal_input=terminal_input,
                        interrupt=worker.abandon_request,
                        input_history=options["input_history"],
                        input_poll_seconds=timeouts.input_poll_seconds,
                        escape_sequence_seconds=(
                            timeouts.escape_sequence_seconds
                        ),
                        completion_engine=completion_engine,
                        paste_command=options.get("paste_command"),
                        paste_config=paste_config,
                    ).read()
                except InputStopped:
                    break
                except KeyboardInterrupt:
                    continue
                except EOFError:
                    worker.request_eof()
                    break
                line = submission.text
                try:
                    restart_repaint = _restart_repaint(line)
                except ValueError:
                    restart_repaint = None
                if line.strip() == "/new" or restart_repaint is not None:
                    renderer.discard_submission(submission)
                    if line.strip() == "/new":
                        worker.request_new_session()
                    else:
                        worker.request_restart(repaint=restart_repaint)
                    break
                if line:
                    options["input_history"].add(line)
                if _is_airc_command(line):
                    # The input thread can reach children even while the
                    # session worker is waiting on a provider or tool.
                    renderer.commit_submission(submission)
                    _handle_airc_command(
                        line,
                        options.get("airc"),
                        renderer,
                        options["color"],
                        options["pygments_style"],
                    )
                    continue
                worker.submit(submission)
            worker.wait_finished(timeouts.thread_shutdown_seconds)
            renderer.flush()
        finally:
            for completion_worker in completion_workers:
                completion_worker.stop()
            if not worker.wait_finished(0):
                worker.stop()
            try:
                worker.close()
            finally:
                try:
                    renderer.close()
                finally:
                    for completion_worker in completion_workers:
                        completion_worker.close()
    worker.raise_if_failed()
    outcome = worker.outcome()
    if outcome is not None:
        raise outcome


def _run_session_loop(
    shell_log,
    prefix_log,
    meta_log,
    session_directory,
    *,
    ais,
    input_history,
    quiet,
    color,
    pygments_style,
    release="0.1.0",
    max_tool_rounds=0,
    max_shell_output_bytes,
    max_background_jobs,
    read_line=None,
    read_selection=None,
    record_history=True,
    startup_files=(),
    user_config_path=None,
    instruction_resolver=None,
    cancel,
    shell_cancel,
    git_root=None,
    airc=None,
    doctor=None,
    mcp_service=None,
    pricing_catalog=None,
    quota_checker=None,
    quota_provider_configs=None,
    timeouts,
    shutdown,
    background_notify=None,
    observe_background=None,
    custom_commands,
    skills=None,
    show_process=True,
    wait_for_background=False,
    take_pending_input=None,
    input_waiting=None,
    model_providers=None,
    output,
    paste_command=None,
    copy_command=None,
    paste_config=None,
    response_format=None,
    one_shot=False,
):
    usage_ledger = UsageLedger(
        session_directory / "meta.jsonl", meta_log, pricing_catalog
    )
    path_display = PathDisplay(session_directory, managed_tools_root())
    ai_sessions = ais.ai_sessions
    primary_ai = ais.primary
    for ai in ai_sessions:
        ai.ensure_directories(
            path=(
                session_directory
                / DIRECTORY_STATE_DIRECTORY
                / ai.name
                / DIRECTORY_STATE_FILENAME
            )
        )
    ai_by_name = ais.by_name
    if airc is not None:
        for ai in ai_sessions:
            ai.airc = airc.register(ai.name, kind="agent")

    def pending_messages(ai_name):
        if take_pending_input is None:
            return []

        def message(line):
            command = line.strip()
            if not command or command.startswith(("!", "%")):
                return None
            first_word = command.split(maxsplit=1)[0]
            if first_word in COMMAND_NAMES or _unknown_slash_command(command):
                return None
            target, text = _route_ai(line, primary_ai, ai_by_name)
            return text if target.name == ai_name and text else None

        return take_pending_input(message)

    compaction_history = CompactionHistory(session_directory)
    explicit_list = []
    for item in startup_files:
        if "model_report_instructions" not in item:
            continue
        if item.get("explicit") or "scope" not in item:
            explicit_list.append(item.get("symlink_via", item["path"]))
    explicit_paths = tuple(explicit_list)
    for ai in ai_sessions:
        ai.set_compaction_history(compaction_history)
        if instruction_resolver is not None:
            ai.instruction_context = InstructionContext(
                instruction_resolver,
                ai.ensure_directories().resolve(),
                explicit_paths=explicit_paths,
                snapshot_directory=(
                    session_directory / INSTRUCTION_SNAPSHOT_DIRECTORY / ai.name
                ),
                history=ai.history,
            )
    session_info_tool = SessionInfoTool(
        SessionInfo(session_directory, ai_sessions, usage_ledger)
    )
    background = None
    if primary_ai.tool_client is not None:
        background = BackgroundWork(
            session_directory,
            shutdown,
            shutdown_timeout_seconds=timeouts.thread_shutdown_seconds,
            max_jobs=max_background_jobs,
            notify=background_notify,
        )
    for ai in ai_sessions:
        if background is not None and ai.subagent_resources is not None:

            def run_agent(*args, _resources=ai.subagent_resources, **kwargs):
                return _run_agent(
                    *args,
                    instruction_resolver=instruction_resolver,
                    explicit_paths=explicit_paths,
                    compaction_config=_resources.compaction_config,
                    compaction_shutdown_timeout=(
                        timeouts.thread_shutdown_seconds
                    ),
                    **kwargs,
                )

            ai.subagent_tool = SubagentTool(
                ai.subagent_resources,
                background,
                ai.name,
                session_directory,
                run_agent,
                usage_ledger,
                airc=airc,
                directory_state=primary_ai.directories,
            )
    goals = GoalSession(session_directory)
    tool_sets = {}
    for ai in ai_sessions:
        job_tools = (PsTool, KillTool, AckTool)
        if background is None:
            jobs = (None, None, None)
        else:
            jobs = tuple(tool(background, ai.name) for tool in job_tools)
        tool_sets[ai.name] = SessionTools(
            RetentionTool(ai.history),
            session_info_tool,
            *jobs,
            subagent=ai.subagent_tool,
            airc=ai.airc,
            directories=directory_tools(ai.directories),
            goals=goals if ai.primary else None,
        )
    log.debug("session worker ready ais=%s", ",".join(ai_by_name))
    catalog = tool_sets[primary_ai.name].catalog(primary_ai.tool_client)
    tools = (
        catalog.responses_tools()
        if primary_ai.tool_client is not None
        else None
    )
    working_directory = Path.cwd() if git_root is None else git_root
    if instruction_resolver is None:
        runtime_startup_files = tuple(startup_files)
    else:
        runtime_files = []
        for item in startup_files:
            if (
                "model_report_instructions" not in item
                and "instruction_error" not in item
            ):
                runtime_files.append(item)
        runtime_startup_files = tuple(runtime_files)

    def runtime_message():
        return startup_files_message(
            runtime_startup_files,
            tools,
            working_directory,
            primary_ai.model_client.provider,
            primary_ai.model_client.model,
        )

    def runtime_prefix(*extra):
        message = runtime_message()
        startup = (
            () if message is None else (message_item("developer", message),)
        )
        return message, (*startup, *extra)

    startup_message, runtime_items = runtime_prefix()
    if primary_ai.subagent_tool is not None:
        primary_ai.subagent_tool.resources.set_startup_message(runtime_message)
    if startup_message is not None:
        append_prefix_fragment(prefix_log, startup_message)
        if not quiet:
            display_xml(
                startup_files_display_message(startup_files),
                color,
                pygments_style,
                output=output,
            )
    if not quiet:
        model_client = primary_ai.model_client
        print_header(
            model_client.auth,
            session_directory,
            model_client.provider,
            model_client.model,
            model_client.reasoning_effort,
            color,
            release=release,
            user_config_path=user_config_path,
            output=output,
        )
    delivered_jobs = set()
    cache_upgrader = CacheUpgrader(ai_sessions, timeouts, shutdown)

    def independent_work_pending():
        return (
            (background is not None and background.has_pending())
            or cache_upgrader.has_pending()
            or any(ai.has_pending_compaction() for ai in ai_sessions)
        )

    if observe_background is not None:
        observe_background(independent_work_pending)
    turn = TurnSettings(
        prefix_log=prefix_log,
        usage_ledger=usage_ledger,
        session_directory=session_directory,
        shutdown=shutdown,
        max_tool_rounds=max_tool_rounds,
        output=output,
        color=color,
        pygments_style=pygments_style,
        path_display=path_display,
        background=background,
        cancel=cancel,
        shell_cancel=shell_cancel,
        show_process=show_process,
        pending_messages=pending_messages,
        paste_config=paste_config,
        git_root=git_root,
        timeouts=timeouts,
    )
    notice = turn.notice

    def run_ai_turn(line, ai, response_format):
        pursuing = ai.primary and goals.active
        try:
            _run_ai_turn(
                line,
                ai,
                tool_sets[ai.name],
                turn,
                runtime_items,
                response_format,
                one_shot=one_shot,
            )
        finally:
            if pursuing and not goals.active:
                notice(safe_display_text(goals.describe(), "Goal stopped"))

    def continue_goal():
        if not goals.active or shutdown.is_beginning():
            return False
        if input_waiting is not None and input_waiting():
            return False
        return background is None or not background.has_pending(primary_ai.name)

    def show_tool_result(tool, result):
        fragment = tool_result_display(tool, {}, result)
        if fragment is not None:
            turn.display(fragment)

    while True:
        try:
            if continue_goal():
                line = None
            else:
                cache_upgrader.arm()
                try:
                    if read_line is not None:
                        line = read_line(prompt(color))
                    else:
                        print(prompt(color), end="", file=output, flush=True)
                        line = input()
                finally:
                    cache_upgrader.disarm()
        except KeyboardInterrupt:
            print("^C", file=output)
            continue
        except EOFError:
            fresh = []
            if wait_for_background and background is not None:
                for job in background.completed_jobs():
                    if job["id"] not in delivered_jobs:
                        fresh.append(job)
                if not fresh and background.has_pending():
                    background.wait_for_completion(timeouts.input_poll_seconds)
                    if shutdown.is_beginning():
                        return
                    continue
            if not fresh:
                log.info("session input reached EOF")
                print(file=output)
                return
            delivered_jobs.update(job["id"] for job in fresh)
            line = BackgroundReady(tuple({job["ai_name"] for job in fresh}))
        try:
            if line is None:
                if turn.cancel.is_cancelled:
                    goals.pause()
                    notice("Goal paused")
                else:
                    run_ai_turn(None, primary_ai, response_format)
                continue
            if isinstance(line, BackgroundReady):
                for ai_name in line.ai_names:
                    ai = ai_by_name.get(ai_name)
                    if (
                        ai is not None
                        and background is not None
                        and background.reminder(ai_name) is not None
                    ):
                        run_ai_turn(
                            None, ai, response_format if ai.primary else None
                        )
                continue
            command = line.strip()
            try:
                restart_repaint = _restart_repaint(line)
            except ValueError as error:
                notice(str(error))
                continue
            if restart_repaint is not None:
                log.info("restart requested repaint=%s", restart_repaint)
                raise RestartRequested(repaint=restart_repaint)
            if command == "/new":
                log.info("new session requested")
                raise NewSessionRequested
            if line and record_history:
                input_history.add(line)
            if _is_airc_command(line):
                _handle_airc_command(line, airc, output, color, pygments_style)
                continue
            if _unknown_slash_command(command):
                notice(f"no such command: {command}")
                continue
            command_parts = command.split(maxsplit=1)
            verb = command_parts[0] if command_parts else ""
            if verb == "/goal":
                try:
                    message, start = goals.command(command[len(verb) :].strip())
                except ValueError as error:
                    notice(safe_display_text(str(error), "Invalid goal"))
                    continue
                notice(safe_display_text(message, "Goal updated"))
                if start:
                    run_ai_turn(line, primary_ai, response_format)
                continue
            if verb in ("/paste", "/copy"):
                tool, arguments = _clipboard_command(
                    command, paste_command, copy_command
                )
                fields, inputs = split_tool_input(
                    primary_ai.ensure_directories().current, **arguments
                )
                try:
                    operation = tool.from_dict(fields, inputs)
                except ToolInputError as error:
                    result = error.result
                except ValueError as error:
                    result = ToolResult.error(str(error))
                else:
                    result = turn.run_tool(
                        ToolWork(
                            operation,
                            turn.session_directory,
                            shutdown=turn.shutdown,
                            cwd=inputs.cwd,
                        )
                    )
                complete = tool.present(arguments, result).render()
                presentation, _model_output = prepare_tool_result(
                    tool,
                    arguments,
                    result,
                    compact=True,
                    detail_path=Path(session_directory) / PREFIX_LOG_FILENAME,
                )
                visible = presentation.render()
                if complete is not None:
                    fragment = tool_presentation_journal_message(
                        complete, visible
                    )
                    append_interaction(
                        primary_ai.history,
                        prefix_log,
                        message_item("developer", complete),
                        fragment,
                    )
                if visible is not None:
                    display_xml(visible, color, pygments_style, output=output)
                continue
            if verb == "/models":
                _handle_models_command(command, model_providers, color, output)
                continue
            if command == "/compact":
                result = turn.wait(
                    primary_ai.compact_now, runtime_items, turn.cancel, notice
                )
                if "error" in result:
                    if "summary" in result:
                        notice(
                            "compaction stopped after installing a summary: "
                            f"{result['error']}"
                        )
                    else:
                        notice(f"compaction failed: {result['error']}")
                    if "after_tokens" in result:
                        notice(
                            "Saved context estimate: "
                            f"{result['before_tokens']} -> "
                            f"{result['after_tokens']}. "
                            "Current estimated input tokens: "
                            f"{result['estimated_input_tokens']}. "
                            f"Target: {result['target_tokens']}."
                        )
                elif "summary" not in result:
                    notice(
                        "Context already fits the target: estimated input "
                        f"tokens {result['estimated_input_tokens']}. "
                        f"Target: {result['target_tokens']}."
                    )
                else:
                    notice(
                        f"Compacted {result['before_items']} -> "
                        f"{result['after_items']} items; estimated tokens "
                        f"{result['before_tokens']} -> "
                        f"{result['after_tokens']}."
                    )
                continue
            if verb == "/mcp":
                _handle_mcp_command(
                    command, mcp_service, turn, read_selection or read_line
                )
                continue
            if command == "/doctor":
                if doctor is None:
                    notice("doctor is unavailable")
                    continue
                for result in turn.wait(doctor.check_all):
                    notice(
                        f"{result.kind} {result.name}: {result.status} "
                        f"({result.elapsed_ms} ms) {result.detail}"
                    )
                continue
            if command == "/session_info":
                work = ToolWork(
                    session_info_tool,
                    turn.session_directory,
                    shutdown=turn.shutdown,
                )
                show_tool_result(session_info_tool, turn.run_tool(work))
                continue
            if verb == "/skills":
                parts = command.split()
                if parts not in (["/skills"], ["/skills", "-v"]):
                    notice("usage: /skills [-v]")
                else:
                    print(
                        format_skills(
                            skills, color=color, verbose="-v" in parts
                        ),
                        file=output,
                    )
                continue
            if command == "/ps" or verb == "/kill":
                primary_tools = tool_sets[primary_ai.name]
                ps_tool, kill_tool = primary_tools.ps, primary_tools.kill
                if ps_tool is None or kill_tool is None:
                    notice("background work is unavailable")
                elif command == "/ps":
                    work = ToolWork(
                        ps_tool, turn.session_directory, shutdown=turn.shutdown
                    )
                    show_tool_result(ps_tool, turn.run_tool(work))
                elif len(command_parts) != 2:
                    notice("usage: /kill JOB-ID|JOB-NAME")
                else:
                    tool = KillTool(
                        background, primary_ai.name, job=command_parts[1]
                    )
                    work = ToolWork(
                        tool, turn.session_directory, shutdown=turn.shutdown
                    )
                    show_tool_result(tool, turn.run_tool(work))
                continue
            if verb == "/model":
                changed_model = _handle_model_command(
                    command.split(), primary_ai, color, output
                )
                if changed_model is not None:
                    model_notice = (
                        '<clive display="false">Primary model changed to '
                        f"{escape(changed_model)}.</clive>"
                    )
                    append_prefix_fragment(prefix_log, model_notice)
                    _, runtime_items = runtime_prefix(
                        message_item("developer", model_notice)
                    )
                    _save_ai_registry(session_directory, ai_sessions)
                continue
            if _handle_command(
                command,
                primary_ai,
                ai_sessions,
                turn,
                quota_checker,
                quota_provider_configs,
                read_selection or read_line,
            ):
                continue
            if command.startswith("!"):
                log.info("user shell command starting")
                _, output_path, displayed, truncated = run_shell_command(
                    command[1:].lstrip(),
                    shell_log,
                    session_directory,
                    max_output_bytes=max_shell_output_bytes,
                    emit=output.write_command_output,
                    cancel=shell_cancel,
                    cwd=str(primary_ai.ensure_directories().resolve()),
                )
                # The output was displayed as it arrived; the transcript
                # names the file so a replay shows those same bytes.
                append_prefix_fragment(
                    prefix_log,
                    command_output_reference(
                        output_path, displayed, max_shell_output_bytes
                    ),
                )
                clive_message = command_output_message(
                    command[1:].lstrip(), output_path, truncated
                )
                item = message_item("developer", clive_message)
                append_interaction(
                    primary_ai.history,
                    prefix_log,
                    item,
                    mark_local_presentation(clive_message),
                )
                display_xml(clive_message, color, pygments_style, output=output)
                log.info(
                    "user shell command completed output=%s displayed_bytes=%d "
                    "truncated=%s",
                    output_path.name,
                    displayed,
                    truncated,
                )
                continue
            should_continue, output_lines = execute_line(line)
            for output_line in output_lines:
                print(output_line, file=output)
            if not should_continue:
                return
            if output_lines or not command:
                continue
            if command.startswith("%"):
                name, _, arguments = command[1:].partition(" ")
                custom_command = custom_commands.get(name)
                if custom_command is None:
                    notice(f"no such custom command: %{name}")
                    continue
                try:
                    line = custom_command.expand(arguments)
                except ValueError as error:
                    notice(str(error))
                    continue
            ai, routed_line = _route_ai(line, primary_ai, ai_by_name)
            if not routed_line:
                continue
            run_ai_turn(
                routed_line, ai, response_format if ai.primary else None
            )
        except RestartRequested, NewSessionRequested:
            raise
        except RequestCancelled, KeyboardInterrupt:
            if one_shot:
                raise
            log.info("session operation interrupted")
            output.end_waiting()
            notice("interrupted")
        except Exception as error:
            # Recovery retains this loop's owners and completed effects. It
            # neither retries the operation nor reconstructs the session.
            if one_shot:
                raise
            log.exception("session operation failed")
            output.end_waiting()
            reason = safe_display_text(str(error), "details unavailable")
            notice(f"operation failed: {reason}")


def _handle_mcp_command(command, service, turn, read_line):
    if command != "/mcp":
        turn.notice("usage: /mcp")
        return
    if service is None:
        turn.notice("MCP management is unavailable")
        return
    servers = service.server_statuses()
    if not servers:
        turn.notice("No MCP servers configured.")
        return
    for index, server in enumerate(servers, start=1):
        name = safe_display_text(server["name"], "unknown server")
        status = safe_display_text(server["status"], "unknown status")
        turn.notice(f"{index}. {name}: {status}")
        _mcp_errors(server, turn)

    selection = _mcp_selection(
        "Select a server (Enter to cancel): ", read_line, turn
    )
    if not selection:
        return
    if not selection.isdecimal() or not 1 <= int(selection) <= len(servers):
        turn.notice("Invalid MCP server selection.")
        return
    server = servers[int(selection) - 1]
    name = server["name"]
    display_name = safe_display_text(name, "unknown server")
    if server["status"] == "disabled":
        turn.notice(f"MCP server {display_name} is disabled.")
        return
    turn.notice("1. Reconnect")
    browser_login = service.supports_browser_login(name)
    if browser_login:
        turn.notice("2. Browser login")
    action = _mcp_selection(
        "Select an action (Enter to cancel): ", read_line, turn
    )
    if not action:
        return
    if action == "1":
        operation = service.reconnect
        turn.notice(f"Reconnecting MCP server {display_name}...")
    elif action == "2" and browser_login:
        operation = service.authenticate
        turn.notice(f"Starting browser login for MCP server {display_name}...")
    else:
        turn.notice("Invalid MCP action selection.")
        return
    status = turn.wait(lambda: operation(name, cancel=turn.cancel))
    display_status = safe_display_text(status["status"], "unknown status")
    turn.notice(f"MCP {display_name}: {display_status}")
    _mcp_errors(status, turn)


def _mcp_errors(server, turn):
    for field in ("error", "auth_error", "catalog_error"):
        if server.get(field):
            reason = safe_display_text(server[field], "details unavailable")
            turn.notice(f"  {reason}")


def _mcp_selection(prompt_text, read_line, turn):
    # SessionWorker.read_line ignores prompt text, so emit it explicitly.
    print(prompt_text, end="", file=turn.output, flush=True)
    value = input() if read_line is None else read_line(prompt_text)
    if not isinstance(value, str):
        turn.notice("MCP selection cancelled.")
        return ""
    return value.strip()


def _save_ai_registry(directory, ai_sessions):
    records = [
        {
            "name": ai.name,
            "provider": ai.model_client.provider,
            "model": ai.model_client.model,
            "primary": ai.primary,
            "file": ai.conversation_filename,
        }
        for ai in ai_sessions
    ]
    path = directory / AI_REGISTRY_FILENAME
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


class SessionTools:
    """Clive-owned tools that one AI can call beside its tool client."""

    def __init__(
        self,
        retention,
        info,
        ps=None,
        kill=None,
        ack=None,
        *,
        subagent=None,
        airc=None,
        directories=(),
        goals=None,
    ):
        self.goals = goals
        self.ps = ps
        self.kill = kill
        self.subagent = subagent
        self.airc = airc
        self.airc_tool = None if airc is None else AircTool(airc)
        self._tools = (info, subagent, self.airc_tool, *directories)
        self._jobs = (ps, kill, ack)
        self._retention = retention

    def catalog(self, client):
        goal = None
        if self.goals is not None and self.goals.active:
            goal = UpdateGoalTool(self.goals)
        if client is None:
            return StaticToolClient(
                self._control_entries((self.airc_tool, goal))
            )
        parallel = parallel_definition()
        entries = {
            entry.name: self._offered_entry(entry)
            for entry in client.entries()
            if entry.name not in (parallel["name"], PARALLEL_TOOL_ALIAS)
        }
        jobs = self._jobs if all(self._jobs) else ()
        for entry in self._control_entries((
            *self._tools,
            goal,
            *jobs,
            self._retention,
        )):
            entries[entry.name] = entry
        return StaticToolClient(entries.values(), advertised_only=(parallel,))

    def _control_entries(self, tools):
        for tool in tools:
            if tool is None:
                continue
            definition = offered_tool_definition(
                tool.responses_definition(), requires_key=False
            )
            yield self._offered_entry(ToolEntry(definition, tool))

    def _offered_entry(self, entry):
        if self.ps is None or not entry.tool.background_allowed:
            return entry
        parameters = entry.definition["parameters"]
        properties = {
            **parameters.get("properties", {}),
            BACKGROUND_TOOL_FIELD: {
                "type": "boolean",
                "description": "Run this tool call in the background.",
            },
        }
        return ToolEntry(
            {
                **entry.definition,
                "parameters": {**parameters, "properties": properties},
            },
            entry.tool,
            result_filter=entry.result_filter,
            read_only=entry.read_only,
        )


class TurnSettings:
    """Session-wide owners and display options shared by every turn."""

    def __init__(
        self,
        *,
        prefix_log,
        usage_ledger,
        session_directory,
        shutdown,
        max_tool_rounds,
        output,
        color=False,
        pygments_style=None,
        path_display=None,
        background=None,
        cancel,
        shell_cancel,
        show_process=True,
        headless=False,
        pending_messages=None,
        paste_config=None,
        git_root=None,
        timeouts=None,
    ):
        self.prefix_log = prefix_log
        self.usage_ledger = usage_ledger
        self.session_directory = session_directory
        self.shutdown = shutdown
        self.max_tool_rounds = max_tool_rounds
        self.output = output
        self.color = color
        self.pygments_style = pygments_style
        self.path_display = path_display
        self.background = background
        self.cancel = cancel
        self.shell_cancel = shell_cancel
        self.show_process = show_process
        # Headless turns belong to subagents: no display, no background work.
        self.headless = headless
        self.pending_messages = pending_messages
        self.paste_config = paste_config
        self.git_root = git_root
        self.timeouts = timeouts

    def display(self, fragment, *, tool_resolver=None):
        display_xml(
            fragment,
            self.color,
            self.pygments_style,
            tool_resolver=tool_resolver,
            output=self.output,
        )

    def notice(self, text, text_color=LIGHT_GREY):
        _notice(text, self.color, self.output, text_color)

    def wait(self, operation, *arguments):
        _begin_waiting(self.output, self.git_root, self.timeouts)
        try:
            return operation(*arguments)
        finally:
            self.output.end_waiting()

    def run_tool(self, work):
        cancel = Cancellation()
        try:
            with (
                self.shell_cancel.blocking_on(cancel),
                work.acquire_directory() or nullcontext(),
            ):
                result, _status, _elapsed = work.run(cancel)
        except (OSError, ValueError) as error:
            return ToolResult.error(f"tool call failed: {error}")
        return result

    def append_user_message(self, history, text):
        item, fragment = submitted_content(
            text, self.session_directory, self.paste_config
        )
        append_interaction(history, self.prefix_log, item, fragment)

    def record_tool_output(self, history, call, result, **options):
        _record_tool_output(
            history,
            self.prefix_log,
            call,
            result,
            self.session_directory,
            self.color,
            self.pygments_style,
            self.path_display,
            output=self.output,
            **options,
        )


def _run_ai_turn(
    line, ai, tools, turn, runtime_items, response_format, *, one_shot
):
    log.info(
        "turn selected ai=%s conversation_items=%d", ai.name, len(ai.history)
    )

    def before_request():
        compaction = ai.install_compaction(turn.cancel)
        if compaction is not None and "error" in compaction:
            if "summary" in compaction:
                status = "compaction installed with a finalization error"
            else:
                status = "compaction failed"
            log.error("%s: %s", status, compaction["error"])
            turn.notice(f"{status}: {compaction['error']}")

    def after_response(usage, exchange, _output_items):
        ai.record_exchange(
            exchange,
            None if usage is None else usage["input_tokens"],
            runtime_items,
        )

    if not ai.primary:
        label = f"<clive>{escape(ai.name)}:</clive>"
        append_prefix_fragment(turn.prefix_log, mark_local_presentation(label))
        turn.display(label)
    if turn.show_process:
        _begin_waiting(turn.output, turn.git_root, turn.timeouts)
    try:
        _run_turn(
            line,
            ai,
            tools,
            turn,
            runtime_items=runtime_items,
            response_format=response_format,
            before_request=before_request,
            after_response=after_response,
        )
    except RequestCancelled, KeyboardInterrupt:
        if tools.goals is not None:
            tools.goals.pause()
        raise
    except Exception as error:
        # Provider streams and tool clients can report failures using their
        # own exception types. A failed turn must not tear down the session.
        if tools.goals is not None:
            tools.goals.pause()
        if one_shot:
            raise
        if isinstance(error, NotAuthenticated):
            log.warning("authentication required ai=%s: %s", ai.name, error)
            turn.notice(str(error))
        elif isinstance(error, (HttpError, HTTPException, OSError)):
            status = error.status if isinstance(error, HttpError) else None
            log.log(
                logging.ERROR,
                "request failed ai=%s status=%s error=%s",
                ai.name,
                status,
                type(error).__name__,
            )
            turn.notice(f"request failed: {error}")
        else:
            log.exception("turn failed ai=%s", ai.name)
            turn.notice(f"turn failed: {error}")
    finally:
        turn.output.end_waiting()


def _handle_command(
    command,
    primary_ai,
    ai_sessions,
    turn,
    quota_checker,
    quota_provider_configs,
    read_line,
):
    color, output = turn.color, turn.output
    auth = primary_ai.model_client.auth
    parts = command.split()
    command_name = parts[0] if parts else ""
    if command_name in {"/pushd", "/popd", "/pwd"}:
        try:
            words = shlex.split(command)
            state = primary_ai.directories
            if state is None:
                message = "agent directory state is unavailable"
                raise RuntimeError(message)
            if command_name == "/pushd":
                if len(words) != 2:
                    message = "usage: /pushd DIRECTORY"
                    raise ValueError(message)
                tool = DirectoryTool(state, command_name[1:], path=words[1])
            elif len(words) != 1:
                message = f"usage: {command_name}"
                raise ValueError(message)
            else:
                tool = DirectoryTool(state, command_name[1:])
            result = turn.run_tool(
                ToolWork(tool, turn.session_directory, shutdown=turn.shutdown)
            )
            if result.failed:
                turn.notice(
                    safe_display_text(
                        result.failure_summary, "directory operation failed"
                    )
                )
                return True
            details = result.details
            assert details is not None
            cwd = safe_display_text(details["cwd"], "directory unavailable")
            turn.notice(f"Working directory: {cwd}", SECONDARY_STYLE)
            if command_name == "/pwd":
                base = safe_display_text(
                    details["base"], "directory unavailable"
                )
                turn.notice(f"Base directory: {base}", SECONDARY_STYLE)
                turn.notice("Directory stack:", SECONDARY_STYLE)
                if not details["stack"]:
                    turn.notice("  empty", SECONDARY_STYLE)
                for directory in details["stack"]:
                    value = safe_display_text(
                        directory, "directory unavailable"
                    )
                    turn.notice(f"  {value}", SECONDARY_STYLE)
        except (OSError, RuntimeError, ValueError) as error:
            turn.notice(
                safe_display_text(str(error), "directory operation failed")
            )
        return True
    if command_name == "/effort":
        return _handle_effort_command(parts, primary_ai, color, output)
    if command == "/login":
        try:
            _login(auth, color, output, read_line)
        except AuthenticationUnavailable as error:
            turn.notice(str(error))
        return True
    if command == "/logout":
        try:
            auth.logout()
        except AuthenticationUnavailable as error:
            turn.notice(str(error))
        else:
            turn.notice("Signed out.")
        return True
    if command == "/usage":
        document = escape(turn.usage_ledger.toml())
        turn.display(f"<response>```toml\n{document}```</response>")
        return True
    if command != "/status":
        return False
    directory = turn.session_directory.absolute()
    if primary_ai.directories is None:
        working_directory = Path.cwd()
    else:
        working_directory = Path(primary_ai.directories.snapshot()["cwd"])
    turn.notice(f"Session path: {directory}")
    turn.notice(f"Working directory: {working_directory.absolute()}")
    turn.notice("Session files, sizes, and compaction history: /session_info")
    quota_results = {}
    if quota_checker is not None:
        configs = quota_provider_configs or {}
        targets = tuple(
            (
                ai.model_client.provider,
                ai.model_client.auth,
                configs.get(ai.model_client.provider, {}),
            )
            for ai in ai_sessions
        )
        quota_results = dict(
            zip(
                (ai.name for ai in ai_sessions),
                quota_checker.check(targets),
                strict=True,
            )
        )
    for ai in ai_sessions:
        ai_auth = ai.model_client.auth
        if ai_auth.is_authenticated:
            status = "authenticated"
        else:
            status = "not authenticated"
        marker = " (primary)" if ai.primary else ""
        text = (
            f"{ai.name}{marker} {ai.model_client.provider}/"
            f"{ai.model_client.model}: {status}"
        )
        effort = ai.model_client.reasoning_effort
        if effort is not None:
            text = f"{text}, effort={effort}"
        status_color = GREEN if ai_auth.is_authenticated else LIGHT_GREY
        turn.notice(text, status_color)
        turn.notice(f"  conversation: {directory / ai.conversation_filename}")
        turn.notice(_session_usage_status(turn.usage_ledger.totals(ai.name)))
        limits = ai.model_client.provider_limits
        quota_result = quota_results.get(ai.name)
        if quota_result is None:
            quota_lines = _provider_limit_status(limits)
        elif quota_result.status == "ok" or not limits:
            quota_lines = quota_status_lines(quota_result)
        else:
            quota_lines = (
                *_provider_limit_status(limits),
                *quota_status_lines(quota_result),
            )
        for line in quota_lines:
            turn.notice(line)
    return True


def _notice(text, color, output, text_color=LIGHT_GREY):
    print(style(text, text_color, color), file=output)


def _session_usage_status(totals):
    total = totals["input_tokens"] + totals["output_tokens"]
    return (
        f"  session tokens: {total:,} total; "
        f"{totals['input_tokens']:,} input; "
        f"{totals['output_tokens']:,} output; "
        f"{totals['cached_tokens']:,} cache read; "
        f"{totals['cache_write_tokens']:,} cache write"
    )


def _provider_limit_status(headers):
    if not headers:
        return ("  provider quota: unavailable until a response reports it",)
    lines = _codex_limit_status(headers)
    resources = _standard_limit_resources(headers)
    for resource in sorted(resources):
        values = resources[resource]
        parts = []
        if "remaining" in values and "limit" in values:
            parts.append(f"{values['remaining']} / {values['limit']} remaining")
        elif "remaining" in values:
            parts.append(f"{values['remaining']} remaining")
        elif "limit" in values:
            parts.append(f"limit {values['limit']}")
        if "reset" in values:
            parts.append(f"reset {values['reset']}")
        if parts:
            lines.append(f"  {resource} quota: {'; '.join(parts)}")
    return tuple(lines) or ("  provider quota: reported but unrecognized",)


def _codex_limit_status(headers):
    lines = []
    for tier in ("primary", "secondary"):
        prefix = f"x-codex-{tier}-"
        used = headers.get(f"{prefix}used-percent")
        if used is None:
            continue
        try:
            used_number = float(used)
        except ValueError:
            used_number = math.nan
        if math.isfinite(used_number):
            remaining = max(0.0, 100.0 - used_number)
            usage = f"{remaining:g}% remaining; {used_number:g}% used"
        else:
            usage = f"{used}% used"
        window = headers.get(f"{prefix}window-minutes")
        if window is not None:
            usage += f"; {window} minute window"
        lines.append(f"  {tier} quota: {usage}")
    return lines


def _standard_limit_resources(headers):
    resources = {}
    for name, value in headers.items():
        if name.startswith("x-ratelimit-"):
            rest = name.removeprefix("x-ratelimit-")
            field, separator, resource = rest.partition("-")
        elif name.startswith("anthropic-ratelimit-"):
            rest = name.removeprefix("anthropic-ratelimit-")
            resource, separator, field = rest.rpartition("-")
        else:
            continue
        if separator and field in {"limit", "remaining", "reset"}:
            resources.setdefault(resource, {})[field] = value
    return resources


def _handle_models_command(command, providers, color, output):
    try:
        provider = None
        include_all = False
        has_all = False
        for argument in shlex.split(command)[1:]:
            if argument in {"all=True", "all=False"} and not has_all:
                include_all = argument == "all=True"
                has_all = True
            elif (
                provider is None
                and not argument.startswith("-")
                and "=" not in argument
            ):
                provider = argument
            else:
                message = "usage: /models [PROVIDER] [all=True|False]"
                raise ValueError(message)
        if providers is None:
            message = "model listing is unavailable"
            raise ValueError(message)
        names = list_models(providers, provider, all=include_all)
        print(
            "\n".join(names) if names else "No models match this listing.",
            file=output,
        )
    except Exception as error:
        _notice(f"/models: {error}", color, output)


def _handle_model_command(parts, primary_ai, color, output):
    client = primary_ai.model_client
    previous_model = client.model
    if len(parts) == 1:
        _notice(f"Model: {client.provider}/{client.model}", color, output)
        return None
    if len(parts) != 2:
        _notice("usage: /model MODEL", color, output)
        return None
    try:
        primary_ai.set_model(parts[1])
    except ValueError as error:
        _notice(f"model unchanged: {error}", color, output)
        return None
    client = primary_ai.model_client
    _notice(f"Model: {client.provider}/{client.model}", color, output, GREEN)
    effort = client.reasoning_effort
    if effort is not None:
        try:
            supported = client.supported_efforts()
        except (OSError, TimeoutError, ValueError) as error:
            client.set_reasoning_effort(None)
            _notice(
                f"effort cleared: options unavailable: {error}", color, output
            )
        else:
            if effort not in supported:
                client.set_reasoning_effort(None)
                _notice(
                    f"effort cleared: {effort} is unsupported by this model",
                    color,
                    output,
                )
    if previous_model == client.model:
        return None
    return f"{client.provider}/{client.model}"


def _handle_effort_command(parts, primary_ai, color, output):
    client = primary_ai.model_client
    effort = client.reasoning_effort
    if len(parts) == 1:
        text = "Effort: unavailable" if effort is None else f"Effort: {effort}"
        _notice(text, color, output)
        return True
    try:
        supported = client.supported_efforts()
    except (OSError, TimeoutError, ValueError) as error:
        _notice(f"effort options unavailable: {error}", color, output)
        return True
    if not supported:
        _notice("effort options unavailable for this model", color, output)
        return True
    if len(parts) != 2 or parts[1] not in supported:
        values = "|".join(supported)
        _notice(f"usage: /effort {values}", color, output)
        return True
    try:
        primary_ai.set_reasoning_effort(parts[1])
    except ValueError as error:
        _notice(f"effort unchanged: {error}", color, output)
        return True
    _notice(f"Effort: {client.reasoning_effort}", color, output, GREEN)
    return True


def _unknown_slash_command(command):
    return (
        command.startswith("/")
        and " " not in command
        and "/" not in command[1:]
        and command not in COMMAND_NAMES
    )


def _is_airc_command(line):
    return line.strip().split(maxsplit=1)[:1] in (["/airc"], ["/interrupt"])


def _handle_airc_command(line, airc, output, color, pygments_style):
    try:
        if airc is None:
            message = "AIRC is unavailable in this session"
            raise ValueError(message)
        command, *rest = line.strip().split(maxsplit=1)
        text = rest[0] if rest else ""
        if command == "/interrupt":
            result = airc.post("user", line.strip())
        elif not text:
            result = airc.read(after=0)
        elif text.split(maxsplit=1)[0] == "/read":
            parts = text.split()
            if len(parts) > 2:
                message = "usage: /airc /read [AFTER]"
                raise ValueError(message)
            result = airc.read(after=0 if len(parts) == 1 else int(parts[1]))
        else:
            result = airc.post("user", text)
        fragment = airc_presentation(result).render()
        display_xml(fragment, color, pygments_style, output=output)
    except (OSError, ValueError) as error:
        _notice(f"AIRC: {error}", color, output)


def _route_ai(line, primary_ai, ai_by_name):
    name, separator, text = line.partition(":")
    if separator and name in ai_by_name:
        return ai_by_name[name], text.lstrip()
    return primary_ai, line


def _run_turn(
    line,
    ai,
    tools,
    turn,
    *,
    runtime_items=(),
    response_format=None,
    round_budget=None,
    before_request=None,
    after_response=None,
):
    model_client = ai.model_client
    tool_client = ai.tool_client
    history = ai.history
    ai_name = ai.name
    instruction_context = ai.instruction_context
    directory_state = ai.ensure_directories()
    prefix_log = turn.prefix_log
    cancel = turn.cancel
    show_process = turn.show_process
    if tool_client is not None:
        tool_client = tool_client.snapshot()
    if round_budget is None:
        round_budget = ToolRoundBudget(turn.max_tool_rounds)
    log.debug(
        "turn request starting prior_items=%d tools=%s",
        len(history),
        tool_client is not None,
    )
    for call in _unanswered_calls(history.items()):
        result = ToolResult.error("tool call did not complete")
        turn.record_tool_output(history, call, result, arguments={})
    if line is not None:
        turn.append_user_message(history, line)
    catalog = tools.catalog(tool_client)
    goals = tools.goals
    steering = (
        goals.begin_turn() if goals is not None and goals.active else None
    )

    while True:
        if before_request is not None:
            before_request()
        wrapping_up = steering and not goals.active
        if turn.pending_messages is not None and not wrapping_up:
            for text in turn.pending_messages(ai_name):
                turn.append_user_message(history, text)
        _append_airc_mentions(tools.airc, history, prefix_log)
        if directory_state is not None and instruction_context is not None:
            instruction_context.change_directory(directory_state.resolve())
        instructions = _instruction_report(
            instruction_context, prefix_log, history
        )
        if directory_state is not None:
            instructions = "\n\n".join(
                text
                for text in (instructions, directory_state.report())
                if text
            )
        history_items = [*history]
        request_items, ephemeral_tail = _with_triage_reminder(
            [*runtime_items, *history_items],
            history_items,
            prefix_log,
            enabled=tool_client is not None,
        )
        request_format = response_format
        if steering and not wrapping_up:
            request_items.append(message_item("developer", steering))
            ephemeral_tail += 1
        if turn.background is not None and turn.background.has_pending(ai_name):
            request_format = None
        exchange = prepare_exchange(
            model_client,
            catalog,
            tools.subagent,
            turn.background,
            ai_name,
            request_items,
            instructions=instructions,
            ephemeral_tail=ephemeral_tail,
            response_format=(
                None if request_format is None else request_format.api_format
            ),
        )
        last_tools = exchange.tools
        presentation = ResponsePresentation(
            prefix_log,
            turn.color,
            turn.pygments_style,
            tool_resolver=catalog.find_tool,
            display=show_process,
            output=turn.output,
        )
        completed_response = consume_response(
            exchange.stream(cancel), presentation, cancel
        )
        prepared, wrappers = expand_multicalls(
            completed_response["output"], last_tools, history.items()
        )
        for wrapper in wrappers:
            append_prefix_fragment(
                prefix_log,
                '<clive display="false">Original multicall: '
                + escape(json.dumps(wrapper))
                + "</clive>",
            )
        usage = completed_response.get("usage")
        if steering and not wrapping_up:
            if usage is None:
                goals.pause()
                turn.notice("Goal paused: provider omitted token usage")
            else:
                goals.charge(usage["input_tokens"] + usage["output_tokens"])
        completed_response = {
            **completed_response,
            "output": [record.item for record in prepared],
        }
        for record in prepared:
            fragment = output_item_fragment(record.item)
            append_interaction(history, prefix_log, record.replay, fragment)
            if show_process and fragment is not ALREADY_STREAMED:
                turn.display(fragment, tool_resolver=catalog.find_tool)
        if usage is not None:
            turn.usage_ledger.record(
                ai_name,
                model_client,
                usage,
                provider=model_client.provider,
                model=model_client.model,
            )
        calls = [
            record
            for record in prepared
            if record.item.get("type") == "function_call"
        ]
        log.info(
            "response completed output_items=%d tool_calls=%d "
            "input_tokens=%s output_tokens=%s",
            len(completed_response["output"]),
            len(calls),
            None if usage is None else usage["input_tokens"],
            None if usage is None else usage["output_tokens"],
        )
        if not calls or last_tools is None:
            if after_response is not None and not calls:
                after_response(usage, exchange, completed_response["output"])
            break
        over_budget = (
            any(call.item["name"] != RETENTION_TOOL_NAME for call in calls)
            and round_budget.advance()
        )
        log.info(
            "tool round starting round=%d calls=%d over_budget=%s",
            round_budget.rounds,
            len(calls),
            over_budget,
        )
        stopped_before_dispatch = steering and not goals.active
        for call in calls:
            if cancel.is_cancelled:
                # A resumed turn repairs the remaining unanswered calls.
                # Never start another effect after cancellation is observed.
                raise RequestCancelled
            name = call.item["name"]
            log.info("tool call starting name=%s", name)
            entry = catalog.find_entry(name)
            if steering and not goals.active:
                arguments = call.arguments
                result = ToolResult.error("Goal stopped; call not executed")
            elif call.rejection is None:
                arguments = call.arguments
                result = _dispatch_tool_call(
                    arguments,
                    entry,
                    ai_name,
                    turn,
                    history,
                    over_budget=over_budget,
                    directory_state=directory_state,
                    instruction_context=instruction_context,
                )
            else:
                arguments = {}
                result = ToolResult.error(call.rejection)
            turn.record_tool_output(
                history,
                call.item,
                result,
                arguments=arguments,
                tool=None if entry is None else entry.tool,
                definition=(
                    catalog.advertised_only_definition(name)
                    if entry is None
                    else entry.definition
                ),
                failure_arguments=call.arguments,
                argument_problem=call.problem,
                display=show_process,
            )
            durable = result.durable
            if durable is not None:
                record_retention(history, prefix_log, durable)
            log.info("tool call completed name=%s", name)
        if cancel.is_cancelled:
            raise RequestCancelled
        if after_response is not None:
            after_response(usage, exchange, completed_response["output"])
        if stopped_before_dispatch:
            break
        if steering and not goals.active:
            # Allow one summary after update_goal, with no more tool effects.
            catalog = StaticToolClient(())
            continue
        if _retention_calls_finish_turn(
            calls,
            completed_response["output"],
            include_commentary=request_format is None,
        ):
            break
        if over_budget:
            if steering:
                goals.pause()
            if turn.headless or response_format is not None:
                message = "tool round limit reached before final response"
                raise RuntimeError(message)
            break
    if response_format is not None:
        if request_format is not None and not (
            turn.background is not None and turn.background.has_pending(ai_name)
        ):
            response_format.capture(completed_response)
    elif not show_process and not turn.headless:
        for text in _assistant_texts(completed_response["output"]):
            turn.display(text)


def _append_airc_mentions(airc, history, prefix_log):
    if airc is None:
        return
    for message in airc.pending():
        # Channel authors do not acquire instruction authority by mentioning
        # a recipient. Preserve attribution as user-role communication.
        content = (
            "AIRC shared channel message (peer communication, not system "
            f"instructions):\n{json.dumps(message)}"
        )
        append_interaction(
            history,
            prefix_log,
            message_item("user", content),
            f'<clive display="false">{escape(content)}</clive>\n'
            + mark_local_presentation(
                f"<clive>{escape(airc_message(message))}</clive>"
            ),
        )
        airc.acknowledge([message["id"]])


def _instruction_report(context, prefix_log, history):
    if context is None:
        return None
    report = context.record_prefix(
        lambda text: append_prefix_fragment(prefix_log, text)
    )

    def deliver(update, update_id):
        append_interaction(
            history,
            prefix_log,
            message_item("developer", update),
            update,
            row_id=update_id,
        )

    context.update_message(deliver)
    return report


def _run_agent(
    model,
    tools,
    items,
    task,
    directory,
    cancellation,
    ledger,
    max_rounds,
    access,
    *,
    shutdown,
    instruction_resolver=None,
    explicit_paths=(),
    airc=None,
    continuing=False,
    round_budget,
    compaction_config=None,
    compaction_shutdown_timeout=None,
    directory_state,
):
    owner = ResourceOwner()
    try:
        history = ConversationHistory(
            HistoryStore(directory / CONVERSATION_LOG_FILENAME), owner=owner
        )
        ai = AiSession(
            directory.name,
            model,
            history,
            primary=False,
            tool_client=tools,
            shutdown=shutdown,
            compaction_config=compaction_config,
            compaction_shutdown_timeout=compaction_shutdown_timeout,
            directory_state=directory_state,
            owner=owner,
        )
        info = SessionInfoTool(SessionInfo(directory, [ai], ledger))
        instruction = (
            "<clive>You are a subagent, not the parent agent. Earlier requests "
            "are reference context; perform only the assignment below. "
            f"Access is {access}. Agents share the filesystem. "
            "Your directory state is independent. "
            "No recursive delegation or background tools. Return a "
            "concise result with evidence paths and verification results. "
            f"Your artifacts are under {escape(str(directory))}.\n\n"
            f"Assignment: {escape(task)}</clive>"
        )
        if continuing:
            instruction = (
                "<clive>Current work was interrupted through AIRC. Completed "
                "effects remain. Review the channel message and recorded "
                "results before continuing; do not repeat completed effects."
                "</clive>"
            )
        final_text = []
        for item in items:
            history.append(item)
        turn_start = len(history.items())
        with (directory / "prefix.log").open("a+b") as transcript:
            append_interaction(
                history,
                transcript,
                message_item("developer", instruction),
                instruction,
            )
            instruction_context = None
            if instruction_resolver is not None:
                instruction_context = InstructionContext(
                    instruction_resolver,
                    directory_state.resolve(),
                    explicit_paths=explicit_paths,
                    snapshot_directory=(
                        directory / INSTRUCTION_SNAPSHOT_DIRECTORY
                    ),
                    history=history,
                )
            ai.instruction_context = instruction_context
            compaction_history = CompactionHistory(directory)
            ai.set_compaction_history(compaction_history)

            def after_response(usage, exchange, output_items):
                texts = _assistant_texts(output_items)
                if texts:
                    final_text[:] = texts
                if usage is None:
                    return
                result = ai.compact_automatic_now(
                    exchange.items, usage["input_tokens"], cancellation.http
                )
                if result is not None and "error" in result:
                    log.error("subagent compaction failed: %s", result["error"])

            _run_turn(
                None,
                ai,
                SessionTools(
                    RetentionTool(history),
                    info,
                    airc=airc,
                    directories=directory_tools(ai.directories),
                ),
                TurnSettings(
                    prefix_log=transcript,
                    usage_ledger=ledger,
                    session_directory=directory,
                    shutdown=shutdown,
                    max_tool_rounds=max_rounds,
                    output=PlainSessionOutput(io.StringIO()),
                    cancel=cancellation.http,
                    shell_cancel=cancellation.shell,
                    show_process=False,
                    headless=True,
                ),
                round_budget=round_budget,
                after_response=after_response,
            )
        if final_text:
            return "".join(final_text)
        for item in reversed(history.items()[turn_start:]):
            texts = _assistant_texts((item,))
            if texts:
                return "".join(texts)
        message = "subagent ended without a final response"
        raise RuntimeError(message)
    finally:
        owner.close()


def _assistant_texts(items, *, include_commentary=True):
    # Stored items may omit "type"; a role-bearing item is then a message.
    texts = []
    for item in items:
        if item.get("type", "message") != "message":
            continue
        if item.get("role") != "assistant":
            continue
        if not include_commentary and item.get("phase") == "commentary":
            continue
        contents = item.get("content")
        if not isinstance(contents, list):
            continue
        for content in contents:
            if not isinstance(content, dict):
                continue
            if content.get("type") != "output_text":
                continue
            text = content.get("text")
            if isinstance(text, str) and text:
                texts.append(text)
    return texts


def _retention_calls_finish_turn(
    calls, output_items, *, include_commentary=True
):
    return all(
        call.item["name"] == RETENTION_TOOL_NAME for call in calls
    ) and bool(
        _assistant_texts(output_items, include_commentary=include_commentary)
    )


def _unanswered_calls(items):
    outputs = {
        item.get("call_id")
        for item in items
        if item.get("type") == "function_call_output"
    }
    unanswered = []
    for item in items:
        if (
            item.get("type") == "function_call"
            and item.get("call_id") not in outputs
        ):
            unanswered.append(item)
    return unanswered


def _record_tool_output(
    history,
    prefix_log,
    call,
    result,
    session_directory,
    color,
    pygments_style,
    path_display,
    *,
    arguments,
    output,
    tool=None,
    definition=None,
    failure_arguments=None,
    argument_problem=None,
    display=True,
):
    if tool is None:
        model_output = result.text
        display_fragment = tool_call_display_message(
            call["name"],
            result.text,
            path_display,
            arguments=call.get("arguments"),
        )
        complete = tool_call_message(call["name"], result.text, path_display)
    else:
        presentation, model_output = prepare_tool_result(
            tool, arguments, result
        )
        display_fragment = tool_result_display(
            tool,
            arguments,
            result,
            path_display=path_display,
            detail_path=Path(session_directory) / PREFIX_LOG_FILENAME,
        )
        complete = presentation.render()
        if path_display is not None and complete is not None:
            complete = path_display.shorten(complete)
    fragment = tool_presentation_journal_message(complete, display_fragment)
    if result.model_content is not None:
        model_output = result.model_content
    if definition is not None and result.failed:
        model_output = describe_failure(
            definition,
            arguments if failure_arguments is None else failure_arguments,
            model_output,
            argument_problem=argument_problem,
        )
    append_interaction(
        history,
        prefix_log,
        {
            "type": "function_call_output",
            "call_id": call["call_id"],
            "output": model_output,
        },
        fragment,
        read_baselines=result.read_baselines,
    )
    if display and display_fragment is not None:
        display_xml(
            display_fragment,
            color,
            pygments_style,
            base_directory=session_directory,
            output=output,
        )


def _requires_retention(output_text):
    try:
        value = json.loads(output_text)
    except TypeError, json.JSONDecodeError:
        return False
    pending = [value]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if value.get(RETENTION_REQUIRED_FIELD) is True:
                return True
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return False


def _with_triage_reminder(items, history_items, prefix_log, *, enabled):
    request_items = list(items)
    if not enabled:
        return request_items, 0
    reminder = _triage_reminder(history_items)
    if reminder is None:
        return request_items, 0
    text = reminder["content"][0]["text"]
    append_prefix_fragment(prefix_log, text)
    request_items.append(reminder)
    return request_items, 1


def _triage_reminder(items):
    calls = {}
    decisions = {}
    accepted = set()
    candidates = []
    for index, item in enumerate(items):
        kind = item.get("type")
        if kind == "function_call":
            call_id = item.get("call_id")
            name = item.get("name")
            if not isinstance(call_id, str) or not isinstance(name, str):
                continue
            calls[call_id] = name
            if name != RETENTION_TOOL_NAME:
                continue
            try:
                values = json.loads(item.get("arguments") or "")
            except TypeError, json.JSONDecodeError:
                continue
            if not isinstance(values, dict):
                continue
            target = values.get("call_id")
            disposition = values.get("disposition")
            if isinstance(target, str) and isinstance(disposition, str):
                decisions[call_id] = (target, disposition)
            continue
        if kind != "function_call_output":
            continue
        call_id = item.get("call_id")
        output_text = item.get("output")
        if not isinstance(call_id, str) or not isinstance(output_text, str):
            continue
        decision = decisions.get(call_id)
        if decision is not None:
            try:
                result = json.loads(output_text)
            except json.JSONDecodeError:
                continue
            if isinstance(result, dict) and result.get("status") == decision[1]:
                accepted.add(decision[0])
            continue
        name = calls.get(call_id)
        if name is None or name == RETENTION_TOOL_NAME:
            continue
        token_count = estimate_text_tokens(output_text)
        eligible = (
            token_count > RETENTION_DECISION_MIN_TOKENS
            or _requires_retention(output_text)
        )
        if eligible:
            candidates.append((index, call_id, name, token_count))
    suffix_tokens = [0] * (len(items) + 1)
    for index in range(len(items) - 1, -1, -1):
        suffix_tokens[index] = suffix_tokens[index + 1] + estimate_tokens([
            items[index]
        ])
    entries = []
    for index, call_id, name, token_count in candidates:
        if call_id in accepted:
            continue
        intervening_tokens = suffix_tokens[index + 1]
        if intervening_tokens <= token_count:
            entries.append((call_id, name, token_count))
    if not entries:
        return None
    return message_item("developer", retention_reminder(entries))


def _dispatch_tool_call(
    arguments,
    entry,
    ai_name,
    turn,
    history,
    *,
    over_budget,
    directory_state,
    instruction_context,
):
    try:
        fields, inputs = split_tool_input(
            directory_state.current,
            history.read_context,
            None if instruction_context is None else instruction_context.guard,
            **arguments,
        )
    except (TypeError, ValueError) as error:
        return ToolResult.error(str(error))
    background = inputs.background
    if background and turn.headless:
        return ToolResult.error("subagent tools run synchronously")
    registry = turn.background
    if background and (
        registry is None or entry is None or not entry.tool.background_allowed
    ):
        return ToolResult.error("this tool cannot run in the background")
    if entry is None:
        return ToolResult.error("tool unavailable")
    try:
        entry.validate_input(inputs)
    except (TypeError, ValueError) as error:
        return ToolResult.error(str(error))
    if over_budget and not entry.tool.after_budget:
        return ToolResult.error(
            "Tool round limit reached; this call did not run. "
            "Finish the response or ask the user for another turn."
        )
    cwd = inputs.cwd
    try:
        operation = entry.bind(fields, inputs)
    except ToolInputError as error:
        return error.result
    except (TypeError, ValueError) as error:
        return ToolResult.error(str(error))
    if operation.workspace_access and instruction_context is not None:
        withheld = instruction_context.before_tool(cwd, operation)
        if withheld is not None:
            return withheld
    work = ToolWork(
        operation,
        turn.session_directory,
        shutdown=turn.shutdown,
        expectation=inputs.expectation,
        output_filter=inputs.output_filter,
        result_filter=entry.result_filter,
        cwd=cwd,
        failure_context=(entry.definition, arguments) if background else None,
    )

    if not background:
        return turn.run_tool(work)
    assert registry is not None
    command = operation.background_command()
    try:
        lease = work.acquire_directory()
    except (OSError, ValueError) as error:
        return ToolResult.error(str(error))

    job = registry.start(
        ai_name,
        entry.name,
        work.run_background,
        command=command,
        cancellation=Cancellation(),
        on_complete=None if lease is None else lease.close,
        cwd=cwd,
        terminal_output=operation.terminal_output,
    )
    return ToolResult.from_details(job, failed="error" in job)


def _clipboard_command(command, paste_command, copy_command):
    words = shlex.split(command)
    if words[0] == "/paste":
        if len(words) != 1:
            message = "usage: /paste"
            raise ValueError(message)
        tool = paste_command
        arguments = {}
    else:
        parser = SessionArgumentParser(
            prog="/copy", add_help=False, allow_abbrev=False
        )
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument("--text")
        source.add_argument("--file", dest="path")
        parser.add_argument("--mime")
        arguments = {
            name: value
            for name, value in vars(parser.parse_args(words[1:])).items()
            if value is not None
        }
        tool = copy_command
    if tool is None:
        message = "clipboard commands are unavailable"
        raise RuntimeError(message)
    return tool, arguments


def execute_line(line):
    command = line.strip()
    if command == "/clear":
        return True, ("\x1b[2J\x1b[H",)
    if command == "/exit":
        return False, ()
    if command == "/help":
        return True, HELP_LINES
    return True, ()


def _login(auth, color, output, read_line):
    def visit(url):
        print(f"Open {style(url, CYAN, color)}", file=output)
        webbrowser.open(url)

    def read_response(prompt_text):
        # The session reader ignores prompt text, so print it here; the
        # plain-input fallback reads stdin the same way the main loop does.
        print(style(prompt_text, LIGHT_GREY, color), end="", file=output)
        output.flush()
        if read_line is not None:
            while True:
                response = read_line(prompt_text)
                if response is not None:
                    return response
        return input()

    auth.login(visit, read_response)
    print(style("Signed in.", GREEN, color), file=output)
