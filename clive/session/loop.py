import json
import os
import queue
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import webbrowser
from contextlib import nullcontext
from contextlib import redirect_stdout
from contextlib import suppress
from http.client import HTTPException
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path
from xml.parsers import expat
from xml.sax.saxutils import escape
from xml.sax.saxutils import quoteattr

from clive.providers.anthropic import Anthropic
from clive.providers.anthropic import AnthropicAuth
from clive.providers.anthropic import ClaudeSubscriptionAuth
from clive.auth import AuthenticationUnavailable
from clive.auth import NotAuthenticated
from clive.editing.undo import UndoManager
from clive.modes.python import PythonMode
from clive.providers.codex import Codex
from clive.providers.codex_auth import CodexAuth
from clive.providers.codex_auth import CredentialStore
from clive.providers.http import HttpError
from clive.providers.meridian import MeridianEndpoint
from clive.session.history import add_history
from clive.session.history import history_values
from clive.session.history import restore_history
from clive.session.rendering import MarkdownStyler
from clive.terminal.diff import render_unified_diff
from clive.terminal.input import InputStopped
from clive.terminal.input import raw_terminal_input
from clive.terminal.input import read_input
from clive.terminal.input import TerminalRenderer
from clive.terminal.table import StreamingTable
from clive.tools.server import BuiltinToolServer
from clive.tools.server import ToolClient

CYAN = "38;2;86;182;194"
GREEN = "38;2;120;200;140"
LIGHT_GREY = "38;2;160;160;160"
YELLOW = "38;2;220;180;80"
INPUT_BACKGROUND = "48;2;24;24;24"
ID_ALPHABET = "ABCDEFGHJKMNPRSTUVWXYZ"
_RESTARTED_ENV = "_CLIVE_RESTARTED"
_RESTART_SESSION_ENV = "_CLIVE_RESTART_SESSION"
_RESTART_HISTORY_FILE = ".restart-history.json"

HELP = (
    "Commands:",
    "  help   show this help",
    "  clear  clear the transcript",
    "  login  sign in to the active provider",
    "  logout sign out of the active provider",
    "  status show active-provider authentication status",
    "  !CMD   run a shell command",
    "  /restart restart Clive in place",
    "  exit   leave Clive",
)


class RestartRequested(Exception):
    pass


class Config:
    def __init__(
        self,
        session_root,
        system_prompt,
        display,
        tools,
        undo,
        python,
        provider,
        codex,
        anthropic,
        startup_files,
    ):
        self.session_root = session_root
        self.system_prompt = system_prompt
        self.display = display
        self.tools = tools
        self.undo = undo
        self.python = python
        self.provider = provider
        self.codex = codex
        self.anthropic = anthropic
        self.startup_files = tuple(startup_files)


class _XmlTerminalFilter:
    def __init__(self, color):
        self._color = color
        self._styles = [None]
        self._elements = []
        self._markdown = MarkdownStyler()
        self._last_character = None
        self._wrote_colored_text = False
        self._table = None
        self._rendered_table = ""
        self._diff = None
        self._degraded = False
        self._parser = expat.ParserCreate()
        self._parser.StartElementHandler = self._start_element
        self._parser.EndElementHandler = self._end_element
        self._parser.CharacterDataHandler = self._write_text
        self._parser.Parse("<stream>")

    def __enter__(self):
        return self

    def __exit__(self, error_type, error, traceback):
        if error_type is None:
            self.close()
        else:
            self._finish_output()

    def feed(self, fragment):
        if not self._color or self._degraded:
            self._write_raw(fragment)
            return
        try:
            self._parser.Parse(fragment)
        except expat.ExpatError:
            self._degrade(fragment)

    def close(self):
        if not self._color or self._degraded:
            self._finish_output()
            return
        try:
            is_final = True
            self._parser.Parse("</stream>", is_final)
        except expat.ExpatError:
            self._degrade("")
        finally:
            self._finish_output()

    def _degrade(self, fragment):
        # Model output is untrusted; malformed XML switches to raw
        # passthrough for the rest of the response instead of raising.
        self._degraded = True
        self._flush_markdown()
        buffered = []
        if self._table is not None:
            buffered.append(self._table.raw)
            self._table = None
        if self._diff is not None:
            buffered.append("".join(self._diff))
            self._diff = None
        pending = "".join(buffered)
        if pending:
            self._write_styled(pending)
        if fragment:
            self._write_raw(f"\x1b[0m{fragment}")

    def _start_element(self, name, attributes):
        if name == "stream":
            return
        self._flush_markdown()
        self._elements.append(name)
        style = self._styles[-1]
        if name == "response":
            style = LIGHT_GREY
        elif name == "clive":
            style = YELLOW
        elif name == "span":
            # An invalid or missing color inherits the parent style; a
            # model formatting mistake must not end the stream.
            span_style = _truecolor(attributes.get("color"))
            if span_style is not None:
                style = span_style
        elif name == "ref":
            style = f"4;{CYAN}"
        elif name == "table":
            try:
                terminal_width = os.get_terminal_size().columns
            except OSError:
                terminal_width = 80
            self._table = StreamingTable(max_width=terminal_width)
            self._rendered_table = ""
        elif name == "diff":
            self._diff = []
        self._styles.append(style)

    def _end_element(self, name):
        if name == "stream":
            return
        self._flush_markdown()
        self._elements.pop()
        if name == "table":
            if self._color and self._table is not None:
                table = self._table
                try:
                    rendered = table.finish()
                except ValueError:
                    self._abandon_table()
                else:
                    self._table = None
                    if _can_replace_output():
                        if rendered != self._rendered_table:
                            self._replace_table(rendered)
                    else:
                        self._write_text(rendered)
            self._table = None
        elif name == "diff":
            if self._color:
                diff = self._diff
                assert diff is not None
                self._write_diff("".join(diff))
            self._diff = None
        self._styles.pop()

    def _write_text(self, text):
        if self._diff is not None:
            self._diff.append(text)
            return
        if not self._color or not text:
            return
        if self._table is not None:
            try:
                for rendered in self._table.feed(text):
                    self._replace_table(rendered)
            except ValueError:
                self._abandon_table()
            return
        if self._markdown_active():
            styled = self._markdown.feed(text, self._styles[-1])
            if styled:
                self._write_raw(styled)
                self._wrote_colored_text = True
            return
        self._write_styled(text)

    def _markdown_active(self):
        return (
            "response" in self._elements
            and self._elements[-1] in ("response", "span")
        )

    def _flush_markdown(self):
        styled = self._markdown.flush(self._styles[-1])
        if styled:
            self._write_raw(styled)
            self._wrote_colored_text = True

    def _write_styled(self, text):
        style = self._styles[-1]
        prefix = "\x1b[0m" if style is None else f"\x1b[{style}m"
        self._write_raw(f"{prefix}{text}", last_character=text[-1])
        self._wrote_colored_text = True

    def _abandon_table(self):
        # Invalid table JSONL degrades to the raw text the model sent;
        # only the table rendering is lost, not the data.
        table = self._table
        assert table is not None
        self._table = None
        if table.raw:
            self._write_styled(table.raw)

    def _replace_table(self, rendered):
        replacement = getattr(sys.stdout, "replace_output", None)
        if callable(replacement):
            if not self._rendered_table:
                style = self._styles[-1]
                prefix = "\x1b[0m" if style is None else f"\x1b[{style}m"
                print(prefix, end="", flush=True)
                self._wrote_colored_text = True
            replacement(self._rendered_table, rendered)
        self._rendered_table = rendered
        self._last_character = rendered[-1]

    def _write_diff(self, document):
        try:
            terminal_width = os.get_terminal_size().columns
        except OSError:
            terminal_width = 80
        rendered = render_unified_diff(document, max_width=terminal_width)
        self._write_raw(rendered, last_character=rendered[-1])
        self._wrote_colored_text = True

    def _write_raw(self, text, *, last_character=None):
        if not text:
            return
        print(text, end="", flush=True)
        self._last_character = last_character or text[-1]

    def _finish_output(self):
        if self._color and self._wrote_colored_text:
            print("\x1b[0m", end="", flush=True)
        if self._last_character not in (None, "\n"):
            print()


def _can_replace_output():
    return callable(getattr(sys.stdout, "replace_output", None))


def main():
    import argparse

    restarted = os.environ.pop(_RESTARTED_ENV, None) == "1"
    restarted_session = os.environ.pop(_RESTART_SESSION_ENV, None)
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config", type=Path, help="path to a TOML configuration file"
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true", help="suppress startup state"
    )
    parser.add_argument(
        "-v", "--verbose", action="count", default=0, help="record metadata"
    )
    parser.add_argument("command", nargs="?", choices=("tail",))
    parser.add_argument("file", nargs="?", type=Path)
    arguments = parser.parse_args()

    if arguments.command == "tail":
        if arguments.file is None:
            parser.error("tail requires a file")
        with suppress(KeyboardInterrupt):
            _tail_meta_log(arguments.file.expanduser())
        return

    config = load_config(arguments.config)
    provider_switch_notice = None
    if restarted_session is None:
        session_directory = create_session_directory(config.session_root)
        conversation = []
    else:
        session_directory = Path(restarted_session)
        previous_provider = _restore_restart_history(session_directory)
        if previous_provider not in (None, config.provider):
            # Conversation items are provider-specific wire formats; a
            # resumed conversation from another provider cannot be sent.
            _retire_conversation(session_directory, previous_provider)
            conversation = []
            provider_switch_notice = (
                f"provider changed from {previous_provider} to "
                f"{config.provider}; starting a new conversation"
            )
        else:
            conversation = _load_conversation(
                session_directory / "conversation.jsonl"
            )
    model_client = _create_model_client(
        config, session_directory.name.removesuffix("_session")
    )
    tool_client = None
    python_mode = None
    tools_enabled = config.tools["enabled"]
    if tools_enabled and model_client.supports_tools:
        undo_manager = UndoManager(
            session_directory / "undo", max_bytes=config.undo["max_bytes"]
        )
        tool_server = BuiltinToolServer(
            Path.cwd(),
            undo_manager,
            shell_timeout_seconds=config.tools["shell_timeout_seconds"],
            max_shell_output_bytes=config.tools["max_shell_output_bytes"],
        )
        python_mode = PythonMode(
            Path.cwd(),
            config.python["command"],
            request_timeout_seconds=config.python["request_timeout_seconds"],
        )
        tool_server.subscribe(python_mode)
        tool_client = ToolClient(tool_server)
    color = (
        config.display["color"]
        and os.environ.get("NO_COLOR") is None
        and sys.stdout.isatty()
    )
    if tools_enabled and not model_client.supports_tools:
        notice = (
            f"tools disabled: the {config.provider} provider does not "
            "support them"
        )
        print(_style(notice, YELLOW, color))
    if provider_switch_notice is not None:
        print(_style(provider_switch_notice, YELLOW, color))
    try:
        with (
            model_client,
            python_mode if python_mode is not None else nullcontext(),
            (session_directory / "shell.log").open(
                "a", encoding="utf-8"
            ) as shell_log,
            (session_directory / "prefix.log").open("a+b") as prefix_log,
            (session_directory / "meta.jsonl").open(
                "a", encoding="utf-8"
            ) as meta_log,
            (session_directory / "conversation.jsonl").open(
                "a", encoding="utf-8"
            ) as conversation_log,
        ):
            _run_session(
                shell_log,
                prefix_log,
                meta_log,
                conversation_log,
                model_client,
                session_directory,
                model_client.provider,
                model_client.model,
                quiet=arguments.quiet or restarted,
                color=color,
                verbosity=arguments.verbose,
                tool_client=tool_client,
                max_tool_rounds=config.tools["max_rounds"],
                initial_conversation=conversation,
                startup_files=config.startup_files,
            )
    except RestartRequested:
        _restart_process(session_directory, config.provider)


def _run_session(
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
    verbosity,
    tool_client=None,
    max_tool_rounds=20,
    initial_conversation=(),
    startup_files=(),
):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return _run_session_loop(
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
            verbosity=verbosity,
            tool_client=tool_client,
            max_tool_rounds=max_tool_rounds,
            initial_conversation=initial_conversation,
            startup_files=startup_files,
        )
    return _run_interactive_session(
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
        verbosity=verbosity,
        tool_client=tool_client,
        max_tool_rounds=max_tool_rounds,
        initial_conversation=initial_conversation,
        startup_files=startup_files,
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
    *,
    quiet,
    color,
    verbosity,
    tool_client,
    max_tool_rounds,
    initial_conversation,
    startup_files,
):
    renderer = TerminalRenderer()
    input_lines = queue.Queue()
    stop = threading.Event()
    ready = threading.Event()
    failures = []
    end_input = object()
    restart_input = object()

    def queued_input(_prompt_text):
        ready.set()
        value = input_lines.get()
        if value is end_input:
            raise EOFError
        if value is restart_input:
            raise RestartRequested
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
                quiet=quiet,
                color=color,
                verbosity=verbosity,
                tool_client=tool_client,
                max_tool_rounds=max_tool_rounds,
                initial_conversation=initial_conversation,
                startup_files=startup_files,
                read_line=queued_input,
                record_history=False,
            )
        except BaseException as error:
            failures.append(error)
        finally:
            stop.set()

    worker = threading.Thread(
        target=run_worker, name="session-worker", daemon=True
    )
    try:
        with redirect_stdout(renderer), raw_terminal_input():
            renderer.start()
            worker.start()
            ready.wait()
            renderer.flush()
            while not stop.is_set():
                try:
                    line = read_input(
                        _prompt(color),
                        renderer=renderer,
                        defer_submission=True,
                        stop=stop,
                        input_is_raw=True,
                    )
                except InputStopped:
                    break
                except KeyboardInterrupt:
                    continue
                except EOFError:
                    input_lines.put(end_input)
                    break
                if line.strip() == "/restart":
                    renderer.discard_submission()
                    input_lines.put(restart_input)
                    break
                if line:
                    add_history(line)
                input_lines.put(line)
            worker.join()
            renderer.flush()
    finally:
        stop.set()
        if worker.is_alive():
            input_lines.put(end_input)
            worker.join()
        renderer.close()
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
    verbosity,
    tool_client=None,
    max_tool_rounds=20,
    read_line=None,
    record_history=True,
    initial_conversation=(),
    startup_files=(),
):
    conversation = list(initial_conversation)
    if not quiet:
        _print_header(
            model_client.auth, session_directory, provider, model, color
        )
    startup_message = _startup_files_message(startup_files)
    if startup_message is not None:
        _append_prefix_fragment(prefix_log, startup_message)
        if not quiet:
            _display_xml(startup_message, color)
    while True:
        try:
            if read_line is None:
                line = read_input(_prompt(color))
            else:
                line = read_line(_prompt(color))
        except KeyboardInterrupt:
            print("^C")
            continue
        except EOFError:
            print()
            return

        command = line.strip()
        if command == "/restart":
            raise RestartRequested
        if line and record_history:
            add_history(line)
        if command == "login":
            try:
                _login(model_client.auth, color)
            except AuthenticationUnavailable as error:
                print(_style(str(error), YELLOW, color))
            continue
        if command == "logout":
            try:
                model_client.auth.logout()
            except AuthenticationUnavailable as error:
                print(_style(str(error), YELLOW, color))
            else:
                print(_style("Signed out.", YELLOW, color))
            continue
        if command == "status":
            status = (
                "Authenticated."
                if model_client.auth.is_authenticated
                else "Not authenticated."
            )
            status_color = (
                GREEN if model_client.auth.is_authenticated else YELLOW
            )
            print(_style(status, status_color, color))
            continue
        if command.startswith("!"):
            _, output_path = run_shell_command(
                command[1:].lstrip(), shell_log, session_directory
            )
            clive_message = _command_output_message(output_path)
            clive_item = _message_item("developer", clive_message)
            _append_conversation_item(
                conversation_log, conversation, clive_item
            )
            _append_prefix_fragment(prefix_log, clive_message)
            _display_xml(clive_message, color)
            continue

        should_continue, output_lines = execute_line(line)
        for output_line in output_lines:
            print(output_line)
        if not should_continue:
            return
        if output_lines or not command:
            continue

        try:
            _run_turn(
                line,
                model_client,
                tool_client,
                conversation,
                conversation_log,
                prefix_log,
                meta_log,
                color=color,
                verbosity=verbosity,
                max_tool_rounds=max_tool_rounds,
            )
        except NotAuthenticated as error:
            print(_style(str(error), YELLOW, color))
        except (HttpError, HTTPException, OSError) as error:
            # A failed exchange must return the user to the prompt; the
            # conversation stays consistent because output items and tool
            # results are only recorded after each stream completes.
            print(_style(f"request failed: {error}", YELLOW, color))


def _run_turn(
    line,
    model_client,
    tool_client,
    conversation,
    conversation_log,
    prefix_log,
    meta_log,
    *,
    color,
    verbosity,
    max_tool_rounds,
):
    user_message = f"<user>{escape(line)}</user>"
    user_item = _message_item("user", user_message)
    response = _request_response(
        model_client, tool_client, [*conversation, user_item]
    )
    _append_conversation_item(conversation_log, conversation, user_item)
    _append_prefix_fragment(prefix_log, user_message)
    rounds = 0
    while True:
        completed_response = _stream_response(response, prefix_log, color)
        for output_item in completed_response["output"]:
            replay_item = dict(output_item)
            replay_item.pop("id", None)
            _append_conversation_item(
                conversation_log, conversation, replay_item
            )
        if verbosity >= 2:
            meta_message = _usage_meta_message(completed_response["usage"])
            _write_jsonl(meta_log, _message_item("developer", meta_message))
        calls = [
            item
            for item in completed_response["output"]
            if item.get("type") == "function_call"
        ]
        if not calls or tool_client is None:
            return
        rounds += 1
        over_budget = rounds > max_tool_rounds
        for call in calls:
            if over_budget:
                output_text = "tool round limit reached"
            else:
                output_text = tool_client.call(call["name"], call["arguments"])
            fragment = _tool_call_message(call["name"], output_text)
            _append_prefix_fragment(prefix_log, fragment)
            _display_xml(fragment, color)
            _append_conversation_item(
                conversation_log,
                conversation,
                {
                    "type": "function_call_output",
                    "call_id": call["call_id"],
                    "output": output_text,
                },
            )
        if over_budget:
            return
        response = _request_response(model_client, tool_client, conversation)


def _stream_response(response, prefix_log, color):
    wrote_text = False
    with _XmlTerminalFilter(color) as terminal_filter:
        while True:
            try:
                delta = next(response)
            except StopIteration as completed:
                if wrote_text:
                    _append_prefix(prefix_log, "\n")
                return completed.value
            wrote_text = True
            _append_prefix(prefix_log, delta)
            terminal_filter.feed(delta)


def _request_response(model_client, tool_client, input_items):
    if tool_client is None:
        return model_client.stream_response(input_items)
    return model_client.stream_response(
        input_items, tools=tool_client.responses_tools()
    )


def _tool_call_message(name, output_text):
    results = _tool_results(output_text)
    diff_fragment = _tool_diff_fragment(results)
    if diff_fragment is not None:
        return diff_fragment
    summary = _summarize_tool_output(results, output_text)
    text = f"{name}: {summary}"
    details = _tool_output_details(results)
    if details:
        text = f"{text}\n{details}"
    return f"<clive>{escape(_legal_xml_text(text))}</clive>"


def _tool_results(output_text):
    """Parse the structured results list, or None for unstructured output."""
    try:
        return json.loads(output_text)["results"]
    except KeyError, TypeError, ValueError:
        return None


def _tool_diff_fragment(results):
    if results is None:
        return None
    diffs = [
        result["diff"]
        for result in results
        if isinstance(result.get("diff"), str) and result["diff"]
    ]
    if not diffs:
        return None
    document = "".join(diffs)
    details = []
    for result in results:
        for file in result.get("files", ()):
            if file.get("status") not in {"failed", "conflict"}:
                continue
            reason = file.get("reason", file["status"])
            details.append(f"{file['path']}: {reason}")
        if result.get("diff"):
            continue
        payload = next(
            (
                result[field]
                for field in ("output", "content", "reason")
                if isinstance(result.get(field), str) and result[field]
            ),
            None,
        )
        if payload is not None:
            details.append(f"{result['key']} {result['status']}\n{payload}")
    suffix = ""
    if details:
        suffix = "\n" + escape(_legal_xml_text("\n".join(details)))
    escaped_diff = escape(_legal_xml_text(document))
    return f"<clive><diff>{escaped_diff}</diff>{suffix}</clive>"


def _tool_output_details(results):
    if results is None:
        return ""
    details = []
    labels_results = len(results) > 1
    for result in results:
        payload = next(
            (
                result[field]
                for field in ("output", "content", "diff", "reason")
                if isinstance(result.get(field), str) and result[field]
            ),
            None,
        )
        if payload is None:
            continue
        if labels_results:
            details.append(f"[{result['key']}]\n{payload}")
        else:
            details.append(payload)
    return "\n".join(details)


def _legal_xml_text(text):
    return "".join(
        character if character in "\t\n\r" or ord(character) >= 32 else "\ufffd"
        for character in text
    )


def _summarize_tool_output(results, output_text):
    if results is None:
        return output_text[:400]
    parts = []
    for result in results:
        status = result["status"]
        files = result.get("files")
        if files:
            status = ",".join(
                f"{file['path']}:{file['status']}" for file in files
            )
        parts.append(f"{result['key']} {status}")
    return "; ".join(parts)


def _append_prefix(prefix_log, text):
    prefix_log.seek(0, os.SEEK_END)
    prefix_log.write(text.encode("utf-8"))
    prefix_log.flush()


def _append_prefix_fragment(prefix_log, fragment):
    _append_prefix(prefix_log, f"{fragment}\n")


def _message_item(role, text):
    return {"role": role, "content": [{"type": "input_text", "text": text}]}


def _append_conversation_item(conversation_log, conversation, item):
    conversation.append(item)
    _write_jsonl(conversation_log, item)


def _write_jsonl(log, value):
    log.write(f"{json.dumps(value, separators=(',', ':'))}\n")
    log.flush()


def _display_xml(fragment, color):
    with _XmlTerminalFilter(color) as terminal_filter:
        terminal_filter.feed(fragment)


def _usage_meta_message(usage):
    input_tokens = usage["input_tokens"]
    output_tokens = usage["output_tokens"]
    details = usage["input_tokens_details"]
    cached_tokens = details["cached_tokens"]
    cache_write_tokens = details["cache_write_tokens"]
    cache_rate = 100 * cached_tokens / input_tokens if input_tokens else 0
    text = (
        f"input {input_tokens}; cached {cached_tokens} ({cache_rate:.1f}%); "
        f"cache write {cache_write_tokens}; output {output_tokens}"
    )
    return (
        '<clive meta="true"><span color="#FF69B4">'
        f"{escape(text)}</span></clive>"
    )


def _render_meta_fragments(fragments):
    for fragment in fragments:
        _display_xml(fragment, color=True)


def _render_jsonl_records(records):
    for record in records:
        item = json.loads(record)
        for content in item.get("content", ()):
            text = content.get("text")
            if isinstance(text, str) and text.lstrip().startswith((
                "<clive",
                "<developer",
                "<response",
                "<user",
            )):
                _display_xml(text, color=True)


def _tail_meta_log(meta_path):
    pending = ""
    is_jsonl = meta_path.suffix == ".jsonl"
    with meta_path.open(encoding="utf-8") as meta_log:
        while True:
            chunk = meta_log.read()
            if not chunk:
                time.sleep(0.1)
                continue
            pending += chunk
            while "\n" in pending:
                fragment, pending = pending.split("\n", maxsplit=1)
                if is_jsonl:
                    _render_jsonl_records((fragment,))
                else:
                    _render_meta_fragments((f"{fragment}\n",))


def _truecolor(value):
    """Translate '#RRGGBB' to an SGR color, or None if it is invalid."""
    if not isinstance(value, str) or len(value) != 7:
        return None
    if not value.startswith("#"):
        return None
    try:
        red = int(value[1:3], 16)
        green = int(value[3:5], 16)
        blue = int(value[5:7], 16)
    except ValueError:
        return None
    return f"38;2;{red};{green};{blue}"


def load_config(config_path, *, workspace=None):
    package_files = files("clive")
    packaged_config_path = package_files.joinpath("default.toml")
    startup_files = [{"path": str(packaged_config_path), "instructions": False}]
    with packaged_config_path.open("rb") as default_file:
        document = tomllib.load(default_file)

    if config_path is None:
        default_config_path = _default_config_path()
        if default_config_path.is_file():
            config_path = default_config_path

    resolved_config_path = None
    if config_path is not None:
        resolved_config_path = config_path.expanduser().resolve()
        startup_files.append({
            "path": str(resolved_config_path),
            "instructions": False,
        })
        with resolved_config_path.open("rb") as config_file:
            overrides = tomllib.load(config_file)
        document = _merge_config(document, overrides)

    system_prompt_file = document["system_prompt_file"]
    if config_path is None or "system_prompt_file" not in overrides:
        system_prompt_path = package_files.joinpath(system_prompt_file)
    else:
        system_prompt_path = Path(system_prompt_file).expanduser()
        if not system_prompt_path.is_absolute():
            if resolved_config_path is None:
                message = "relative prompt requires a user config path"
                raise ValueError(message)
            system_prompt_path = (
                resolved_config_path.parent / system_prompt_path
            )
        system_prompt_path = system_prompt_path.resolve()
    system_prompt = system_prompt_path.read_text(encoding="utf-8")
    startup_files.append({
        "path": str(system_prompt_path),
        "instructions": True,
    })

    if workspace is None:
        workspace = Path.cwd()
    system_prompt, instruction_path = _add_repository_instructions(
        system_prompt, workspace
    )
    if instruction_path is not None:
        startup_files.append({
            "path": str(instruction_path),
            "instructions": True,
        })

    provider = document["provider"]
    if provider not in {"anthropic", "codex"}:
        message = f"unsupported provider {provider!r}"
        raise ValueError(message)

    session_root_value = document["session_root"]
    if not session_root_value:
        return Config(
            _default_session_root(),
            system_prompt,
            document["display"],
            document["tools"],
            document["undo"],
            document["python"],
            provider,
            document["codex"],
            document["anthropic"],
            startup_files,
        )
    session_root = Path(session_root_value).expanduser()
    if not session_root.is_absolute():
        if resolved_config_path is None:
            message = "default session_root must be absolute"
            raise ValueError(message)
        session_root = (resolved_config_path.parent / session_root).resolve()
    return Config(
        session_root,
        system_prompt,
        document["display"],
        document["tools"],
        document["undo"],
        document["python"],
        provider,
        document["codex"],
        document["anthropic"],
        startup_files,
    )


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


def _create_model_client(config, session_id):
    if config.provider == "anthropic":
        authentication = config.anthropic["authentication"]
        if authentication == "api_key":
            auth = AnthropicAuth(os.environ.get("ANTHROPIC_API_KEY"))
            return Anthropic(auth, config.anthropic, config.system_prompt)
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
                config.anthropic,
                config.system_prompt,
                session_id=session_id,
                gateway=gateway,
            )
        message = f"unsupported Anthropic authentication {authentication!r}"
        raise ValueError(message)
    auth = CodexAuth(CredentialStore.default(), config.codex["oauth"])
    return Codex(auth, config.codex, config.system_prompt, session_id)


def _merge_config(defaults, overrides):
    merged = dict(defaults)
    for key, value in overrides.items():
        default = merged.get(key)
        if isinstance(default, dict) and isinstance(value, dict):
            merged[key] = _merge_config(default, value)
        else:
            merged[key] = value
    return merged


def create_session_directory(session_root):
    session_root.mkdir(parents=True, exist_ok=True)
    while True:
        session_directory = session_root / f"{_random_id()}_session"
        try:
            session_directory.mkdir()
        except FileExistsError:
            continue
        return session_directory


def run_shell_command(command, shell_log, session_directory):
    with _open_output_log(session_directory) as output_log:
        with subprocess.Popen(
            ["zsh", "-c", command],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ) as process:
            assert process.stdout is not None
            for output_line in process.stdout:
                print(output_line, end="", flush=True)
                shell_log.write(output_line)
                shell_log.flush()
                output_log.write(output_line)
                output_log.flush()
            return process.wait(), Path(output_log.name)


def _restart_process(session_directory=None, provider=None):
    environment = {**os.environ, _RESTARTED_ENV: "1"}
    if session_directory is not None:
        session_directory = Path(session_directory)
        history_path = session_directory / _RESTART_HISTORY_FILE
        record = {"history": history_values(), "provider": provider}
        history_path.write_text(json.dumps(record), encoding="utf-8")
        environment[_RESTART_SESSION_ENV] = str(session_directory)
    os.execvpe(sys.argv[0], sys.argv, environment)


def _load_conversation(conversation_path):
    with conversation_path.open(encoding="utf-8") as conversation_log:
        return [json.loads(line) for line in conversation_log if line.strip()]


def _retire_conversation(session_directory, previous_provider):
    conversation_path = session_directory / "conversation.jsonl"
    if not conversation_path.is_file():
        return
    retired = session_directory / f"conversation.{previous_provider}.jsonl"
    os.replace(conversation_path, retired)


def _restore_restart_history(session_directory):
    """Restore input history and return the recorded provider, if any."""
    history_path = session_directory / _RESTART_HISTORY_FILE
    if not history_path.is_file():
        return None
    record = json.loads(history_path.read_text(encoding="utf-8"))
    values = record.get("history") if isinstance(record, dict) else None
    if not isinstance(values, list) or not all(
        isinstance(value, str) for value in values
    ):
        message = "invalid restart input history"
        raise ValueError(message)
    restore_history(values)
    history_path.unlink()
    provider = record.get("provider")
    return provider if isinstance(provider, str) else None


def _open_output_log(session_directory):
    while True:
        output_path = session_directory / f"{_random_id()}_output.log"
        try:
            return output_path.open("x", encoding="utf-8")
        except FileExistsError:
            continue


def _random_id():
    return "".join(secrets.choice(ID_ALPHABET) for _ in range(8))


def _command_output_message(output_path):
    path = str(output_path)
    return (
        "<clive>Command output written to "
        f'<ref type="file" path={quoteattr(path)}>{escape(path)}</ref>'
        "</clive>"
    )


def _startup_files_message(startup_files):
    if not startup_files:
        return None
    lines = ["Startup files read:"]
    for item in startup_files:
        suffix = (
            " (included in model instructions)" if item["instructions"] else ""
        )
        lines.append(f"{item['path']}{suffix}")
    text = _legal_xml_text("\n".join(lines))
    return f"<clive>{escape(text)}</clive>"


def _default_session_root():
    xdg_runtime_directory = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime_directory is not None:
        return Path(xdg_runtime_directory)
    return Path(tempfile.gettempdir())


def _default_config_path():
    config_home = os.environ.get("XDG_CONFIG_HOME")
    if config_home and Path(config_home).is_absolute():
        return Path(config_home) / "clive" / "clive.toml"
    return Path.home() / ".config" / "clive" / "clive.toml"


def _print_header(auth, session_directory, provider, model, color):
    title = _style("CLIVE", f"1;{CYAN}", color)
    separator = _style("/", LIGHT_GREY, color)
    release = _style(version("clive"), LIGHT_GREY, color)
    print(f"{title} {separator} {release}")

    model_name = (
        f"{_style(provider, CYAN, color)} {separator} "
        f"{_style(model, GREEN, color)}"
    )
    print(f"{_style('  model    ', LIGHT_GREY, color)}{model_name}")

    auth_status = "signed in" if auth.is_authenticated else "signed out"
    auth_color = GREEN if auth.is_authenticated else YELLOW
    print(
        f"{_style('  auth     ', LIGHT_GREY, color)}"
        f"{_style(auth_status, auth_color, color)}"
    )
    print(
        f"{_style('  session  ', LIGHT_GREY, color)}"
        f"{_style(str(session_directory), CYAN, color)}"
    )


def _style(text, code, color):
    if not color:
        return text
    return f"\x1b[{code}m{text}\x1b[0m"


def _prompt(color):
    if not color:
        return ""
    return f"\x01\x1b[{INPUT_BACKGROUND}m\x02"


def execute_line(line):
    command = line.strip()
    if not command:
        return True, ()
    if command == "clear":
        return True, ("\x1b[2J\x1b[H",)
    if command == "exit":
        return False, ()
    if command == "help":
        return True, HELP
    return True, ()


def _login(auth, color):
    def visit(url):
        print(f"Open {_style(url, CYAN, color)}")
        webbrowser.open(url)

    auth.login(visit)
    print(_style("Signed in.", GREEN, color))
