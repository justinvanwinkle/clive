import readline as _readline

HELP = (
    "Commands:",
    "  help   show this help",
    "  clear  clear the transcript",
    "  exit   leave Clive",
)


def main() -> None:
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
        should_continue, output_lines = execute_line(line)
        for output_line in output_lines:
            print(output_line)
        if not should_continue:
            return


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
    return True, ("No model is configured.",)
