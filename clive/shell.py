import json
import os
import readline as _readline
import secrets
import subprocess
import sys
import tempfile
import tomllib
import webbrowser
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path

from clive.codex import Codex
from clive.codex_auth import CodexAuth
from clive.codex_auth import CredentialStore
from clive.codex_auth import NotAuthenticated

CYAN = "38;2;86;182;194"
GREEN = "38;2;120;200;140"
LIGHT_GREY = "38;2;160;160;160"
YELLOW = "38;2;220;180;80"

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
    def __init__(self, session_root, system_prompt, display, codex):
        self.session_root = session_root
        self.system_prompt = system_prompt
        self.display = display
        self.codex = codex


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config", type=Path, help="path to a TOML configuration file"
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true", help="suppress startup state"
    )
    arguments = parser.parse_args()

    config = load_config(arguments.config)
    session_directory = create_session_directory(config.session_root)
    codex = Codex(
        CodexAuth(CredentialStore.default(), config.codex["oauth"]),
        config.codex,
        config.system_prompt,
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
    ):
        _run_session(
            shell_log,
            prefix_log,
            codex,
            session_directory,
            config.codex["model"],
            quiet=arguments.quiet,
            color=color,
        )


def _run_session(
    shell_log, prefix_log, codex, session_directory, model, *, quiet, color
):
    if not quiet:
        _print_header(codex.auth, session_directory, model, color)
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
            _login(codex.auth, color)
            continue
        if command == "logout":
            codex.auth.logout()
            print(_style("Signed out.", YELLOW, color))
            continue
        if command == "status":
            status = (
                "Signed in."
                if codex.auth.is_authenticated
                else "Not signed in."
            )
            status_color = GREEN if codex.auth.is_authenticated else YELLOW
            print(_style(status, status_color, color))
            continue
        if command.startswith("!"):
            run_shell_command(command[1:].lstrip(), shell_log)
            continue

        should_continue, output_lines = execute_line(line)
        for output_line in output_lines:
            print(output_line)
        if not should_continue:
            return
        if output_lines or not command:
            continue

        prompt = _prompt_with_history(prefix_log, line)
        try:
            response = codex.stream_response(prompt)
        except NotAuthenticated as error:
            print(_style(str(error), YELLOW, color))
            continue

        _append_prefix(prefix_log, line)
        if color:
            print(f"\x1b[{LIGHT_GREY}m", end="")
        try:
            for delta in response:
                _append_prefix(prefix_log, delta)
                print(delta, end="", flush=True)
        finally:
            if color:
                print("\x1b[0m", end="")
        print()


def _prompt_with_history(prefix_log, line):
    prefix_log.seek(0)
    prefix = prefix_log.read()
    return (prefix + line.encode("utf-8")).decode("utf-8")


def _append_prefix(prefix_log, text):
    prefix_log.seek(0, os.SEEK_END)
    prefix_log.write(text.encode("utf-8"))
    prefix_log.flush()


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

    session_root_value = document["session_root"]
    if not session_root_value:
        return Config(
            _default_session_root(),
            system_prompt,
            document["display"],
            document["codex"],
        )
    session_root = Path(session_root_value).expanduser()
    if not session_root.is_absolute():
        if resolved_config_path is None:
            message = "default session_root must be absolute"
            raise ValueError(message)
        session_root = (resolved_config_path.parent / session_root).resolve()
    return Config(
        session_root, system_prompt, document["display"], document["codex"]
    )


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
        session_id = secrets.randbelow(100_000_000)
        session_directory = session_root / f"{session_id:08d}_session"
        try:
            session_directory.mkdir()
        except FileExistsError:
            continue
        return session_directory


def run_shell_command(command, shell_log):
    # A `!` command explicitly requests system-shell parsing.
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
        return process.wait()


def _default_session_root():
    xdg_runtime_directory = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime_directory is not None:
        return Path(xdg_runtime_directory)
    return Path(tempfile.gettempdir())


def _print_header(auth, session_directory, model, color):
    print(_style("[clive]", f"1;{CYAN}", color))
    _print_toml_string("version", version("clive"), color)
    _print_toml_string("provider", "codex", color)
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
