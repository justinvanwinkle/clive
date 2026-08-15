import os
import readline as _readline
import secrets
import subprocess
import tempfile
import tomllib
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from clive.codex import Codex
from clive.codex_auth import CodexAuth
from clive.codex_auth import CredentialStore
from clive.codex_auth import DEVICE_VERIFICATION_URL
from clive.codex_auth import NotAuthenticated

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


@dataclass(frozen=True)
class Config:
    session_root: Path


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config", type=Path, help="path to a TOML configuration file"
    )
    arguments = parser.parse_args()

    config = load_config(arguments.config)
    session_directory = create_session_directory(config.session_root)
    with (session_directory / "shell.log").open(
        "w", encoding="utf-8"
    ) as shell_log:
        _run_session(shell_log)


def _run_session(shell_log: TextIO) -> None:
    codex = Codex(CodexAuth(CredentialStore.default()))
    print("Clive. Type 'help' for commands.")
    while True:
        try:
            line = input("> ")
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
            _login(codex.auth)
            continue
        if command == "logout":
            codex.auth.logout()
            print("Signed out.")
            continue
        if command == "status":
            status = (
                "Signed in."
                if codex.auth.is_authenticated
                else "Not signed in."
            )
            print(status)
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

        try:
            for delta in codex.stream_response(line):
                print(delta, end="", flush=True)
            print()
        except NotAuthenticated as error:
            print(error)


def load_config(config_path: Path | None) -> Config:
    if config_path is None:
        return Config(_default_session_root())

    resolved_config_path = config_path.expanduser().resolve()
    with resolved_config_path.open("rb") as config_file:
        document = tomllib.load(config_file)

    session_root_value = document.get("session_root")
    if session_root_value is None:
        return Config(_default_session_root())
    if not isinstance(session_root_value, str):
        raise TypeError("session_root must be a string")

    session_root = Path(session_root_value).expanduser()
    if not session_root.is_absolute():
        session_root = (resolved_config_path.parent / session_root).resolve()
    return Config(session_root)


def create_session_directory(session_root: Path) -> Path:
    session_root.mkdir(parents=True, exist_ok=True)
    while True:
        session_id = secrets.randbelow(100_000_000)
        session_directory = session_root / f"{session_id:08d}_session"
        try:
            session_directory.mkdir()
        except FileExistsError:
            continue
        return session_directory


def run_shell_command(command: str, shell_log: TextIO) -> int:
    with subprocess.Popen(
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


def _default_session_root() -> Path:
    xdg_runtime_directory = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime_directory is not None:
        return Path(xdg_runtime_directory)
    return Path(tempfile.gettempdir())


def execute_line(line: str) -> tuple[bool, tuple[str, ...]]:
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


def _login(auth: CodexAuth) -> None:
    device = auth.begin_device_authorization()
    print(f"Open {DEVICE_VERIFICATION_URL}")
    print(f"Enter code: {device.user_code}")
    webbrowser.open(DEVICE_VERIFICATION_URL)
    auth.complete_device_authorization(device)
    print("Signed in.")
