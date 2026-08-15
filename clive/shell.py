import json
import os
import readline as _readline
import secrets
import subprocess
import sys
import tempfile
import time
import tomllib
import webbrowser
from contextlib import suppress
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path
from xml.parsers import expat
from xml.sax.saxutils import escape
from xml.sax.saxutils import quoteattr

from clive.anthropic import Anthropic
from clive.anthropic import AnthropicAuth
from clive.auth import AuthenticationUnavailable
from clive.auth import NotAuthenticated
from clive.codex import Codex
from clive.codex_auth import CodexAuth
from clive.codex_auth import CredentialStore

CYAN = "38;2;86;182;194"
GREEN = "38;2;120;200;140"
LIGHT_GREY = "38;2;160;160;160"
YELLOW = "38;2;220;180;80"
ID_ALPHABET = "ABCDEFGHJKMNPRSTUVWXYZ"

HELP = (
    "Commands:",
    "  help   show this help",
    "  clear  clear the transcript",
    "  login  sign in with a Codex subscription",
    "  logout remove stored Codex credentials",
    "  status show Codex authentication status",
    "  !CMD   run a shell command",
    "  exit   leave Clive",
)


class Config:
    def __init__(
        self, session_root, system_prompt, display, provider, codex, anthropic
    ):
        self.session_root = session_root
        self.system_prompt = system_prompt
        self.display = display
        self.provider = provider
        self.codex = codex
        self.anthropic = anthropic


class _XmlTerminalFilter:
    def __init__(self, color):
        self._color = color
        self._styles = [None]
        self._last_character = None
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
        if not self._color:
            self._write_raw(fragment)
        self._parser.Parse(fragment)

    def close(self):
        try:
            is_final = True
            self._parser.Parse("</stream>", is_final)
        finally:
            self._finish_output()

    def _start_element(self, name, attributes):
        if name == "stream":
            return
        current_style = self._styles[-1]
        style = current_style
        if name == "response":
            style = LIGHT_GREY
        elif name == "clive":
            style = YELLOW
        elif name == "span":
            style = _truecolor(attributes["color"])
        elif name == "ref":
            style = f"4;{CYAN}"
        self._styles.append(style)
        self._write_style(style, current_style)

    def _end_element(self, name):
        if name == "stream":
            return
        current_style = self._styles.pop()
        self._write_style(self._styles[-1], current_style)

    def _write_text(self, text):
        if self._color:
            self._write_raw(text)

    def _write_style(self, style, current_style):
        if not self._color or style == current_style:
            return
        if style is None:
            print("\x1b[0m", end="", flush=True)
        else:
            print(f"\x1b[{style}m", end="", flush=True)

    def _write_raw(self, text):
        if not text:
            return
        print(text, end="", flush=True)
        self._last_character = text[-1]

    def _finish_output(self):
        if self._color and self._styles[-1] is not None:
            print("\x1b[0m", end="", flush=True)
        if self._last_character != "\n":
            print()


def main():
    import argparse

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
    session_directory = create_session_directory(config.session_root)
    model_client = _create_model_client(
        config, session_directory.name.removesuffix("_session")
    )
    color = (
        config.display["color"]
        and os.environ.get("NO_COLOR") is None
        and sys.stdout.isatty()
    )
    with (
        (session_directory / "shell.log").open(
            "w", encoding="utf-8"
        ) as shell_log,
        (session_directory / "prefix.log").open("w+b") as prefix_log,
        (session_directory / "meta.jsonl").open(
            "w", encoding="utf-8"
        ) as meta_log,
        (session_directory / "conversation.jsonl").open(
            "w", encoding="utf-8"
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
            quiet=arguments.quiet,
            color=color,
            verbosity=arguments.verbose,
        )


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
):
    conversation = []
    if not quiet:
        _print_header(
            model_client.auth, session_directory, provider, model, color
        )
    while True:
        try:
            line = input(_prompt(color))
        except KeyboardInterrupt:
            print("^C")
            continue
        except EOFError:
            print()
            return

        if line:
            _readline.add_history(line)
        command = line.strip()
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

        user_message = f"<user>{escape(line)}</user>"
        user_item = _message_item("user", user_message)
        try:
            response = model_client.stream_response([*conversation, user_item])
        except NotAuthenticated as error:
            print(_style(str(error), YELLOW, color))
            continue

        _append_conversation_item(conversation_log, conversation, user_item)
        _append_prefix_fragment(prefix_log, user_message)
        completed_response = _stream_response(response, prefix_log, color)
        _append_prefix(prefix_log, "\n")
        for output_item in completed_response["output"]:
            replay_item = dict(output_item)
            replay_item.pop("id", None)
            _append_conversation_item(
                conversation_log, conversation, replay_item
            )
        if verbosity >= 2:
            meta_message = _usage_meta_message(completed_response["usage"])
            _write_jsonl(meta_log, _message_item("developer", meta_message))


def _stream_response(response, prefix_log, color):
    with _XmlTerminalFilter(color) as terminal_filter:
        while True:
            try:
                delta = next(response)
            except StopIteration as completed:
                return completed.value
            _append_prefix(prefix_log, delta)
            terminal_filter.feed(delta)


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
    if len(value) != 7 or not value.startswith("#"):
        message = f"invalid XML color {value!r}"
        raise ValueError(message)
    try:
        red = int(value[1:3], 16)
        green = int(value[3:5], 16)
        blue = int(value[5:7], 16)
    except ValueError as error:
        message = f"invalid XML color {value!r}"
        raise ValueError(message) from error
    return f"38;2;{red};{green};{blue}"


def load_config(config_path):
    package_files = files("clive")
    with package_files.joinpath("default.toml").open("rb") as default_file:
        document = tomllib.load(default_file)

    resolved_config_path = None
    if config_path is not None:
        resolved_config_path = config_path.expanduser().resolve()
        with resolved_config_path.open("rb") as config_file:
            overrides = tomllib.load(config_file)
        document = _merge_config(document, overrides)

    system_prompt_file = document["system_prompt_file"]
    if config_path is None or "system_prompt_file" not in overrides:
        system_prompt = package_files.joinpath(system_prompt_file).read_text(
            encoding="utf-8"
        )
    else:
        system_prompt_path = Path(system_prompt_file).expanduser()
        if not system_prompt_path.is_absolute():
            if resolved_config_path is None:
                message = "relative prompt requires a user config path"
                raise ValueError(message)
            system_prompt_path = (
                resolved_config_path.parent / system_prompt_path
            )
        system_prompt = system_prompt_path.read_text(encoding="utf-8")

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
            provider,
            document["codex"],
            document["anthropic"],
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
        provider,
        document["codex"],
        document["anthropic"],
    )


def _create_model_client(config, session_id):
    if config.provider == "anthropic":
        auth = AnthropicAuth(os.environ.get("ANTHROPIC_API_KEY"))
        return Anthropic(auth, config.anthropic, config.system_prompt)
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
    # A `!` command explicitly requests system-shell parsing.
    with _open_output_log(session_directory) as output_log:
        with subprocess.Popen(  # noqa: S602
            command,
            shell=True,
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


def _default_session_root():
    xdg_runtime_directory = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime_directory is not None:
        return Path(xdg_runtime_directory)
    return Path(tempfile.gettempdir())


def _print_header(auth, session_directory, provider, model, color):
    print(_style("[clive]", f"1;{CYAN}", color))
    _print_toml_string("version", version("clive"), color)
    _print_toml_string("provider", provider, color)
    _print_toml_string("model", model, color)
    key = _style("authenticated", CYAN, color)
    authenticated = "true" if auth.is_authenticated else "false"
    print(f"{key} = {_style(authenticated, YELLOW, color)}")
    _print_toml_string("session", str(session_directory), color)


def _print_toml_string(key, value, color):
    styled_key = _style(key, CYAN, color)
    styled_value = _style(json.dumps(value), GREEN, color)
    print(f"{styled_key} = {styled_value}")


def _style(text, code, color):
    if not color:
        return text
    return f"\x1b[{code}m{text}\x1b[0m"


def _prompt(color):
    if not color:
        return "> "
    return f"\x01\x1b[{CYAN}m\x02>\x01\x1b[0m\x02 "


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
