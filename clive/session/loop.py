import logging
import queue
import shutil
import sys
import threading
import webbrowser
from contextlib import redirect_stdout
from http.client import HTTPException
from xml.sax.saxutils import escape

from clive.auth import AuthenticationUnavailable
from clive.auth import NotAuthenticated
from clive.constants import CYAN
from clive.providers.http import Cancellation
from clive.providers.http import HttpError
from clive.providers.http import RequestCancelled
from clive.session.compaction import BackgroundCompaction
from clive.session.history import add_history
from clive.session.history import ALREADY_STREAMED
from clive.session.history import append_interaction
from clive.session.history import append_prefix_fragment
from clive.session.history import message_item
from clive.session.history import write_jsonl
from clive.session.rendering import command_output_message
from clive.session.rendering import command_output_reference
from clive.session.rendering import display_xml
from clive.session.rendering import GREEN
from clive.session.rendering import LIGHT_GREY
from clive.session.rendering import output_item_fragment
from clive.session.rendering import print_header
from clive.session.rendering import prompt
from clive.session.rendering import replay_transcript
from clive.session.rendering import startup_files_message
from clive.session.rendering import stream_response
from clive.session.rendering import StreamInterrupted
from clive.session.rendering import style
from clive.session.rendering import tool_call_display_message
from clive.session.rendering import tool_call_message
from clive.session.rendering import usage_meta_message
from clive.terminal.carpet import WaitIndicator
from clive.terminal.input import InputStopped
from clive.terminal.input import raw_terminal_input
from clive.terminal.input import read_input
from clive.terminal.input import TerminalRenderer
from clive.tools.shell import DEFAULT_MAX_SHELL_OUTPUT_BYTES
from clive.tools.shell import run_shell_command
from clive.tools.shell import ShellCancellation

log = logging.getLogger(__name__)

HELP = (
    "Commands:",
    "  /help    show this help",
    "  /clear   clear the terminal",
    "  /new     start a new session",
    "  /login   sign in to the active provider",
    "  /logout  sign out of the active provider",
    "  /status  show active-provider authentication status",
    "  !CMD   run a shell command",
    "  /restart restart Clive in place",
    "  /exit    leave Clive",
)


class RestartRequested(Exception):
    pass


class NewSessionRequested(Exception):
    pass


class AiSession:
    """Own one AI's client and independent provider conversation."""

    def __init__(
        self,
        name,
        model_client,
        conversation_log,
        conversation=(),
        *,
        primary,
        tool_client=None,
        compaction_target_tokens=None,
    ):
        self.name = name
        self.model_client = model_client
        self.conversation_log = conversation_log
        self.conversation = list(conversation)
        self.primary = primary
        self.tool_client = tool_client
        self.compaction = (
            None
            if compaction_target_tokens is None
            else BackgroundCompaction(
                model_client, conversation_log, compaction_target_tokens
            )
        )

    def install_compaction(self):
        if self.compaction is None:
            return None
        return self.compaction.install(self.conversation)

    def start_compaction(self, request_items, input_tokens):
        if self.compaction is None:
            return False
        return self.compaction.start(
            self.conversation, request_items, input_tokens
        )

    def close(self):
        if self.compaction is not None:
            self.compaction.close()


def _display_raw(text):
    """Show command output exactly as the command wrote it."""
    print(text, end="", flush=True)


def _signal_renderer(name):
    """Tell the terminal renderer about a wait, when there is one.

    The worker writes through the renderer as its standard output in an
    interactive session and through a plain stream otherwise, which is
    the same test the repaint path already makes.
    """
    method = getattr(sys.stdout, name, None)
    if callable(method):
        method()


def run_session(
    shell_log,
    prefix_log,
    meta_log,
    conversation_log,
    model_client,
    session_directory,
    provider,
    model,
    *,
    quiet,
    color,
    release="0.1.0",
    tool_client=None,
    max_tool_rounds=20,
    max_shell_output_bytes=DEFAULT_MAX_SHELL_OUTPUT_BYTES,
    initial_conversation=(),
    startup_files=(),
    terminal_screen=None,
    show_waiting=True,
    waiting_config=None,
    carpet_id=None,
    redraw_journal=False,
    ai_sessions=None,
):
    runner = _run_session_loop
    extra = {}
    if sys.stdin.isatty() and sys.stdout.isatty():
        runner = _run_interactive_session
        # Only the interactive renderer can draw a waiting strip.
        extra["show_waiting"] = show_waiting
        extra["waiting_config"] = waiting_config
        extra["carpet_id"] = carpet_id
        extra["redraw_journal"] = redraw_journal
    log.info(
        "session loop starting interactive=%s provider=%s model=%s",
        runner is _run_interactive_session,
        provider,
        model,
    )
    return runner(
        shell_log,
        prefix_log,
        meta_log,
        conversation_log,
        model_client,
        session_directory,
        provider,
        model,
        quiet=quiet,
        color=color,
        release=release,
        tool_client=tool_client,
        max_tool_rounds=max_tool_rounds,
        max_shell_output_bytes=max_shell_output_bytes,
        initial_conversation=initial_conversation,
        startup_files=startup_files,
        terminal_screen=terminal_screen,
        ai_sessions=ai_sessions,
        **extra,
    )


def _run_interactive_session(
    shell_log,
    prefix_log,
    meta_log,
    conversation_log,
    model_client,
    session_directory,
    provider,
    model,
    **options,
):
    waiting = None
    waiting_config = options.pop("waiting_config")
    carpet_id = options.pop("carpet_id")
    redraw_journal = options.pop("redraw_journal")
    if options.pop("show_waiting") and options["color"]:
        # The strip is drawn entirely in background color, so it has no
        # meaning without color and is simply not drawn.
        waiting = WaitIndicator(
            waiting_config,
            carpet_id,
            initial_width=shutil.get_terminal_size().columns,
        )

    def replay_journal(stream):
        replay_transcript(
            session_directory / "prefix.log", options["color"], stream
        )

    renderer = TerminalRenderer(
        terminal_screen=options.pop("terminal_screen", None),
        waiting=waiting,
        journal_replay=replay_journal,
    )
    input_lines = queue.Queue()
    stop = threading.Event()
    ready = threading.Event()
    busy = threading.Event()
    cancel = Cancellation()
    shell_cancel = ShellCancellation()
    failures = []
    end_input = object()
    restart_input = object()
    new_input = object()

    def abandon_request():
        """Report whether there was work in flight to abandon."""
        if not busy.is_set():
            return False
        cancel.cancel()
        shell_cancel.cancel()
        return True

    def queued_input(_prompt_text):
        # Reaching here is what idle means: the worker has finished the
        # previous line and cannot act on an interrupt until it has
        # another. Clearing both here, rather than when a turn starts,
        # keeps an interrupt raised the instant a line was submitted.
        busy.clear()
        cancel.reset()
        shell_cancel.reset()
        ready.set()
        value = input_lines.get()
        if value is end_input:
            raise EOFError
        if value is restart_input:
            raise RestartRequested
        if value is new_input:
            raise NewSessionRequested
        busy.set()
        renderer.commit_submission()
        return value

    def run_worker():
        try:
            _run_session_loop(
                shell_log,
                prefix_log,
                meta_log,
                conversation_log,
                model_client,
                session_directory,
                provider,
                model,
                **options,
                read_line=queued_input,
                record_history=False,
                cancel=cancel,
                shell_cancel=shell_cancel,
            )
        except BaseException as error:
            failures.append(error)
        finally:
            stop.set()

    worker = threading.Thread(
        target=run_worker, name="session-worker", daemon=True
    )
    try:
        with redirect_stdout(renderer), raw_terminal_input() as terminal_input:
            renderer.start()
            if redraw_journal:
                renderer.redraw_journal()
            worker.start()
            ready.wait()
            renderer.flush()
            while not stop.is_set():
                try:
                    line = read_input(
                        prompt(options["color"]),
                        renderer=renderer,
                        defer_submission=True,
                        stop=stop,
                        terminal_input=terminal_input,
                        interrupt=abandon_request,
                    )
                except InputStopped:
                    break
                except KeyboardInterrupt:
                    continue
                except EOFError:
                    abandon_request()
                    input_lines.put(end_input)
                    break
                if line.strip() in {"/new", "/restart"}:
                    renderer.discard_submission()
                    signal = (
                        new_input if line.strip() == "/new" else restart_input
                    )
                    input_lines.put(signal)
                    break
                if line:
                    add_history(line)
                # Marked busy here, not in the worker: the gap before the
                # worker starts is exactly when an impatient interrupt
                # arrives, and it must not be read as an idle prompt.
                busy.set()
                input_lines.put(line)
            worker.join()
            renderer.flush()
    finally:
        stop.set()
        if worker.is_alive():
            input_lines.put(end_input)
            worker.join()
        renderer.close()
        if waiting is not None:
            waiting.close()
    if failures:
        raise failures[0]


def _run_session_loop(
    shell_log,
    prefix_log,
    meta_log,
    conversation_log,
    model_client,
    session_directory,
    provider,
    model,
    *,
    quiet,
    color,
    release="0.1.0",
    tool_client=None,
    max_tool_rounds=20,
    max_shell_output_bytes=DEFAULT_MAX_SHELL_OUTPUT_BYTES,
    read_line=None,
    record_history=True,
    initial_conversation=(),
    startup_files=(),
    cancel=None,
    shell_cancel=None,
    terminal_screen=None,
    ai_sessions=None,
):
    del terminal_screen
    if ai_sessions is None:
        ai_sessions = [
            AiSession(
                "primary",
                model_client,
                conversation_log,
                initial_conversation,
                primary=True,
                tool_client=tool_client,
            )
        ]
    primary_ais = [ai for ai in ai_sessions if ai.primary]
    if len(primary_ais) != 1:
        message = "exactly one AI session must be primary"
        raise ValueError(message)
    names = [ai.name for ai in ai_sessions]
    if len(set(names)) != len(names):
        message = "AI session names must be unique"
        raise ValueError(message)
    primary_ai = primary_ais[0]
    ai_by_name = {ai.name: ai for ai in ai_sessions}
    log.debug("session worker ready ais=%s", ",".join(names))
    if not quiet:
        print_header(
            model_client.auth,
            session_directory,
            provider,
            model,
            color,
            release,
        )
    tools = None if tool_client is None else tool_client.responses_tools()
    startup_message = startup_files_message(startup_files, tools)
    if startup_message is not None:
        append_prefix_fragment(prefix_log, startup_message)
    while True:
        try:
            line = (
                read_input(prompt(color))
                if read_line is None
                else read_line(prompt(color))
            )
        except KeyboardInterrupt:
            print("^C")
            continue
        except EOFError:
            log.info("session input reached EOF")
            print()
            return
        command = line.strip()
        if command == "/restart":
            log.info("restart requested")
            raise RestartRequested
        if command == "/new":
            log.info("new session requested")
            raise NewSessionRequested
        if line and record_history:
            add_history(line)
        if _handle_command(command, primary_ai, ai_sessions, color):
            continue
        if command.startswith("!"):
            log.info("user shell command starting")
            _, output_path, displayed, truncated = run_shell_command(
                command[1:].lstrip(),
                shell_log,
                session_directory,
                max_output_bytes=max_shell_output_bytes,
                emit=_display_raw,
                cancel=shell_cancel,
            )
            # The output was displayed as it arrived; the transcript
            # names the file so a replay shows those same bytes.
            append_prefix_fragment(
                prefix_log,
                command_output_reference(
                    output_path, displayed, max_shell_output_bytes
                ),
            )
            clive_message = command_output_message(output_path, truncated)
            item = message_item("developer", clive_message)
            append_interaction(
                primary_ai.conversation_log,
                primary_ai.conversation,
                prefix_log,
                item,
                clive_message,
            )
            display_xml(clive_message, color)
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
            print(output_line)
        if not should_continue:
            return
        if output_lines or not command:
            continue
        ai, routed_line = _route_ai(line, primary_ai, ai_by_name)
        log.info(
            "turn selected ai=%s conversation_items=%d",
            ai.name,
            len(ai.conversation),
        )
        compaction = ai.install_compaction()
        if compaction is not None and "error" in compaction:
            log.error("compaction installation failed: %s", compaction["error"])
            message = f"compaction failed: {compaction['error']}"
            print(style(message, LIGHT_GREY, color))
        if not routed_line:
            continue
        if not ai.primary:
            label = f"<clive>{escape(ai.name)}:</clive>"
            append_prefix_fragment(prefix_log, label)
            display_xml(label, color)
        _signal_renderer("begin_waiting")
        try:
            usage, request_items = _run_turn(
                routed_line,
                ai.model_client,
                ai.tool_client,
                ai.conversation,
                ai.conversation_log,
                prefix_log,
                meta_log,
                session_directory,
                color=color,
                max_tool_rounds=max_tool_rounds,
                cancel=cancel,
                shell_cancel=shell_cancel,
            )
            ai.start_compaction(request_items, usage["input_tokens"])
        except StreamInterrupted, RequestCancelled:
            log.info("turn interrupted ai=%s", ai.name)
            print(style("interrupted", LIGHT_GREY, color))
        except NotAuthenticated as error:
            log.warning("authentication required ai=%s: %s", ai.name, error)
            print(style(str(error), LIGHT_GREY, color))
        except (HttpError, HTTPException, OSError) as error:
            log.exception("request failed ai=%s", ai.name)
            print(style(f"request failed: {error}", LIGHT_GREY, color))
        except Exception as error:
            # Provider streams and tool clients can report failures using
            # their own exception types. A failed turn must not tear down the
            # interactive session merely because Clive did not classify one.
            log.exception("turn failed ai=%s", ai.name)
            print(style(f"turn failed: {error}", LIGHT_GREY, color))
        finally:
            _signal_renderer("end_waiting")


def _handle_command(command, primary_ai, ai_sessions, color):
    auth = primary_ai.model_client.auth
    if command == "/login":
        try:
            _login(auth, color)
        except AuthenticationUnavailable as error:
            print(style(str(error), LIGHT_GREY, color))
        return True
    if command == "/logout":
        try:
            auth.logout()
        except AuthenticationUnavailable as error:
            print(style(str(error), LIGHT_GREY, color))
        else:
            print(style("Signed out.", LIGHT_GREY, color))
        return True
    if command != "/status":
        return False
    for ai in ai_sessions:
        ai_auth = ai.model_client.auth
        status = (
            "authenticated" if ai_auth.is_authenticated else "not authenticated"
        )
        marker = " (primary)" if ai.primary else ""
        text = (
            f"{ai.name}{marker} {ai.model_client.provider}/"
            f"{ai.model_client.model}: {status}"
        )
        status_color = GREEN if ai_auth.is_authenticated else LIGHT_GREY
        print(style(text, status_color, color))
    return True


def _route_ai(line, primary_ai, ai_by_name):
    name, separator, text = line.partition(":")
    if separator and name in ai_by_name:
        return ai_by_name[name], text.lstrip()
    return primary_ai, line


def _run_turn(
    line,
    model_client,
    tool_client,
    conversation,
    conversation_log,
    prefix_log,
    meta_log,
    session_directory,
    *,
    color,
    max_tool_rounds,
    cancel=None,
    shell_cancel=None,
):
    log.debug(
        "turn request starting prior_items=%d tools=%s",
        len(conversation),
        tool_client is not None,
    )
    user_message = f"<user>{escape(line)}</user>"
    user_item = message_item("user", user_message)
    request_items = [*conversation, user_item]
    response = _request_response(
        model_client, tool_client, request_items, cancel
    )
    append_interaction(
        conversation_log, conversation, prefix_log, user_item, user_message
    )
    rounds = 0
    while True:
        completed_response = stream_response(
            response, prefix_log, color, cancel
        )
        for output_item in completed_response["output"]:
            replay_item = dict(output_item)
            replay_item.pop("id", None)
            fragment = output_item_fragment(replay_item)
            append_interaction(
                conversation_log,
                conversation,
                prefix_log,
                replay_item,
                fragment,
            )
            if fragment is not ALREADY_STREAMED:
                display_xml(fragment, color)
        meta_message = usage_meta_message(completed_response["usage"])
        write_jsonl(meta_log, message_item("developer", meta_message))
        calls = [
            item
            for item in completed_response["output"]
            if item.get("type") == "function_call"
        ]
        log.info(
            "response completed output_items=%d tool_calls=%d "
            "input_tokens=%s output_tokens=%s",
            len(completed_response["output"]),
            len(calls),
            completed_response["usage"].get("input_tokens"),
            completed_response["usage"].get("output_tokens"),
        )
        if not calls or tool_client is None:
            return completed_response["usage"], request_items
        rounds += 1
        over_budget = rounds > max_tool_rounds
        log.info(
            "tool round starting round=%d calls=%d over_budget=%s",
            rounds,
            len(calls),
            over_budget,
        )
        for call in calls:
            log.info("tool call starting name=%s", call["name"])
            output_text = (
                "tool round limit reached"
                if over_budget
                else tool_client.call(
                    call["name"], call["arguments"], cancel=shell_cancel
                )
            )
            fragment = tool_call_message(call["name"], output_text)
            append_interaction(
                conversation_log,
                conversation,
                prefix_log,
                {
                    "type": "function_call_output",
                    "call_id": call["call_id"],
                    "output": output_text,
                },
                fragment,
            )
            display_fragment = tool_call_display_message(
                call["name"], call["arguments"], output_text
            )
            if display_fragment is not None:
                display_xml(
                    display_fragment, color, base_directory=session_directory
                )
            log.info("tool call completed name=%s", call["name"])
        if over_budget:
            return completed_response["usage"], request_items
        if cancel is not None and cancel.is_cancelled:
            # Tool results are already recorded, so the turn ends with a
            # consistent conversation rather than an unanswered request.
            raise StreamInterrupted
        request_items = list(conversation)
        response = _request_response(
            model_client, tool_client, request_items, cancel
        )


def _request_response(model_client, tool_client, input_items, cancel):
    if tool_client is None:
        return model_client.stream_response(input_items, cancel=cancel)
    return model_client.stream_response(
        input_items, tools=tool_client.responses_tools(), cancel=cancel
    )


def execute_line(line):
    command = line.strip()
    if not command:
        return True, ()
    if command == "/clear":
        return True, ("\x1b[2J\x1b[H",)
    if command == "/exit":
        return False, ()
    if command == "/help":
        return True, HELP
    return True, ()


def _login(auth, color):
    def visit(url):
        print(f"Open {style(url, CYAN, color)}")
        webbrowser.open(url)

    auth.login(visit)
    print(style("Signed in.", GREEN, color))
