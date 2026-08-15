import curses
import textwrap

HELP = (
    "Commands:",
    "  help   show this help",
    "  clear  clear the transcript",
    "  exit   leave Clive",
)


def main() -> None:
    curses.wrapper(_run)


def execute_line(line: str, transcript: list[str]) -> bool:
    command = line.strip()
    if not command:
        return True
    if command == "clear":
        transcript.clear()
        return True

    transcript.append(f"> {line}")
    if command == "exit":
        return False
    if command == "help":
        transcript.extend(HELP)
        return True

    transcript.append("No model is configured.")
    return True


def _run(screen: curses.window) -> None:
    curses.curs_set(1)
    screen.keypad(True)
    transcript = ["Clive. Type 'help' for commands."]
    input_characters: list[str] = []
    scroll_offset = 0

    while True:
        _draw(screen, transcript, input_characters, scroll_offset)
        try:
            key = screen.get_wch()
        except KeyboardInterrupt:
            input_characters.clear()
            transcript.append("^C")
            scroll_offset = 0
            continue

        if key == curses.KEY_RESIZE:
            continue
        if key == curses.KEY_PPAGE:
            height, width = screen.getmaxyx()
            page_size = max(height - 2, 1)
            transcript_height = max(height - 1, 1)
            line_count = len(_wrap_transcript(transcript, max(width - 1, 1)))
            max_offset = max(0, line_count - transcript_height)
            scroll_offset = min(scroll_offset + page_size, max_offset)
            continue
        if key == curses.KEY_NPAGE:
            scroll_offset = max(0, scroll_offset - max(screen.getmaxyx()[0] - 2, 1))
            continue
        if key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
            if input_characters:
                input_characters.pop()
            continue
        if key == "\x03":
            input_characters.clear()
            transcript.append("^C")
            scroll_offset = 0
            continue
        if key == "\x04" and not input_characters:
            return
        if key in ("\n", "\r", curses.KEY_ENTER):
            line = "".join(input_characters)
            input_characters.clear()
            scroll_offset = 0
            if not execute_line(line, transcript):
                return
            continue
        if isinstance(key, str) and key.isprintable():
            input_characters.append(key)


def _draw(
    screen: curses.window,
    transcript: list[str],
    input_characters: list[str],
    scroll_offset: int,
) -> None:
    screen.erase()
    height, width = screen.getmaxyx()
    if height < 2 or width < 4:
        screen.addnstr(0, 0, "Terminal too small", max(width - 1, 0))
        screen.refresh()
        return

    wrapped_lines = _wrap_transcript(transcript, width - 1)
    transcript_height = height - 1
    end = max(0, len(wrapped_lines) - scroll_offset)
    start = max(0, end - transcript_height)
    for row, line in enumerate(wrapped_lines[start:end]):
        screen.addnstr(row, 0, line, width - 1)

    prompt = "> " + "".join(input_characters)
    visible_prompt = prompt[-(width - 1) :]
    screen.addnstr(height - 1, 0, visible_prompt, width - 1)
    screen.move(height - 1, min(len(visible_prompt), width - 1))
    screen.refresh()


def _wrap_transcript(transcript: list[str], width: int) -> list[str]:
    wrapped_lines: list[str] = []
    for line in transcript:
        wrapped_lines.extend(textwrap.wrap(line, width=width) or [""])
    return wrapped_lines
