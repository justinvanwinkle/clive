import readline as _readline
import webbrowser

from .codex import Codex
from .codex_auth import DEVICE_VERIFICATION_URL, CodexAuth, CredentialStore

HELP = (
    "Commands:",
    "  help   show this help",
    "  clear  clear the transcript",
    "  login  sign in with a Codex subscription",
    "  logout remove stored Codex credentials",
    "  status show Codex authentication status",
    "  exit   leave Clive",
)


def main() -> None:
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
            status = "Signed in." if codex.auth.is_authenticated else "Not signed in."
            print(status)
            continue

        should_continue, output_lines = execute_line(line)
        for output_line in output_lines:
            print(output_line)
        if not should_continue:
            return
        if output_lines or not command:
            continue

        for delta in codex.stream_response(line):
            print(delta, end="", flush=True)
        print()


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
