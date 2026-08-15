import curses
import readline
import shutil

PASTE_TRIGGER = "__CLIVE_PASTE_TRIGGER__"
MULTILINE_TRIGGER = "__CLIVE_MULTILINE_TRIGGER__"
PASTE_START_KEY = curses.KEY_MAX + 1
PASTE_END_KEY = curses.KEY_MAX + 2
SHIFT_RETURN_KEY = curses.KEY_MAX + 3


def configure_readline():
    if readline.backend == "editline":
        readline.parse_and_bind(rf'bind -s "\e[200~" "{PASTE_TRIGGER}"')
        readline.parse_and_bind(rf'bind -s "\e[13;2u" "{MULTILINE_TRIGGER}^J"')
        readline.parse_and_bind(
            rf'bind -s "\e[27;2;13~" "{MULTILINE_TRIGGER}^J"'
        )
        return
    readline.parse_and_bind(rf'"\e[200~": "{PASTE_TRIGGER}"')
    readline.parse_and_bind(rf'"\e[13;2u": "{MULTILINE_TRIGGER}\C-j"')
    readline.parse_and_bind(rf'"\e[27;2;13~": "{MULTILINE_TRIGGER}\C-j"')


def read_input(prompt):
    value = input(prompt)
    if PASTE_TRIGGER in value:
        initial = value.replace(PASTE_TRIGGER, "", 1) + "\n"
        return _open_modal(prompt, value, initial, is_pasting=True)
    if MULTILINE_TRIGGER in value:
        initial = value.replace(MULTILINE_TRIGGER, "\n", 1)
        return _open_modal(prompt, value, initial, is_pasting=False)
    return value


def _open_modal(prompt, readline_value, initial, *, is_pasting):
    _erase_readline_input(readline_value)
    value = curses.wrapper(
        lambda screen: ModalEditor(screen, initial, is_pasting).read()
    )
    visible_prompt = prompt.replace("\x01", "").replace("\x02", "")
    print(f"{visible_prompt}{value}")
    return value


def _erase_readline_input(value):
    columns = shutil.get_terminal_size().columns
    occupied_rows = max(1, (2 + len(value)) // columns + 1)
    print(f"\x1b[{occupied_rows}A\r\x1b[J", end="", flush=True)


class ModalEditor:
    def __init__(self, screen, initial, is_pasting):
        self._screen = screen
        self._characters = list(initial)
        self._cursor = len(self._characters)
        self._is_pasting = is_pasting
        self._preferred_column = None

    def read(self):
        curses.curs_set(1)
        curses.use_default_colors()
        self._screen.keypad(1)
        while True:
            self._render()
            key = self._read_key()
            if key == PASTE_START_KEY:
                self._is_pasting = True
                continue
            if key == PASTE_END_KEY:
                self._is_pasting = False
                continue
            if key == SHIFT_RETURN_KEY:
                self._insert("\n")
                continue
            if key in {"\r", "\n", curses.KEY_ENTER}:
                if self._is_pasting:
                    self._insert("\n")
                    continue
                return "".join(self._characters)
            if key == "\x03":
                raise KeyboardInterrupt
            if key == "\x1b":
                raise KeyboardInterrupt
            if key == "\x04":
                if not self._characters:
                    raise EOFError
                self._delete_at_cursor()
                continue
            if key in {"\b", "\x7f", curses.KEY_BACKSPACE}:
                self._delete_before_cursor()
                continue
            if key == curses.KEY_DC:
                self._delete_at_cursor()
                continue
            if key == curses.KEY_LEFT:
                self._cursor = max(0, self._cursor - 1)
                self._preferred_column = None
                continue
            if key == curses.KEY_RIGHT:
                self._cursor = min(len(self._characters), self._cursor + 1)
                self._preferred_column = None
                continue
            if key in {curses.KEY_UP, curses.KEY_DOWN}:
                self._move_vertical(-1 if key == curses.KEY_UP else 1)
                continue
            if key in {curses.KEY_HOME, "\x01"}:
                self._cursor = self._line_start()
                self._preferred_column = None
                continue
            if key in {curses.KEY_END, "\x05"}:
                self._cursor = self._line_end()
                self._preferred_column = None
                continue
            if key == "\x0b":
                del self._characters[self._cursor : self._line_end()]
                continue
            if key == "\x15":
                start = self._line_start()
                del self._characters[start : self._cursor]
                self._cursor = start
                continue
            if key == curses.KEY_RESIZE:
                continue
            if isinstance(key, str) and (key.isprintable() or key == "\t"):
                self._insert(key)

    def _read_key(self):
        key = self._screen.get_wch()
        if key != "\x1b":
            return key
        sequence = ""
        self._screen.timeout(30)
        try:
            while True:
                character = self._screen.get_wch()
                if not isinstance(character, str):
                    return "\x1b"
                sequence += character
                if character.isalpha() or character == "~":
                    break
        except curses.error:
            return "\x1b"
        finally:
            self._screen.timeout(-1)
        return {
            "[200~": PASTE_START_KEY,
            "[201~": PASTE_END_KEY,
            "[13;2u": SHIFT_RETURN_KEY,
            "[27;2;13~": SHIFT_RETURN_KEY,
        }.get(sequence, "\x1b")

    def _insert(self, text):
        self._characters[self._cursor : self._cursor] = text
        self._cursor += len(text)
        self._preferred_column = None

    def _delete_before_cursor(self):
        if not self._cursor:
            return
        self._cursor -= 1
        del self._characters[self._cursor]
        self._preferred_column = None

    def _delete_at_cursor(self):
        if self._cursor < len(self._characters):
            del self._characters[self._cursor]
        self._preferred_column = None

    def _line_start(self):
        text = "".join(self._characters)
        return text.rfind("\n", 0, self._cursor) + 1

    def _line_end(self):
        text = "".join(self._characters)
        end = text.find("\n", self._cursor)
        return len(text) if end == -1 else end

    def _move_vertical(self, direction):
        start = self._line_start()
        column = self._cursor - start
        if self._preferred_column is None:
            self._preferred_column = column
        if direction < 0:
            if start == 0:
                return
            target_end = start - 1
            target_start = (
                "".join(self._characters).rfind("\n", 0, target_end) + 1
            )
        else:
            current_end = self._line_end()
            if current_end == len(self._characters):
                return
            target_start = current_end + 1
            target_end = "".join(self._characters).find("\n", target_start)
            if target_end == -1:
                target_end = len(self._characters)
        self._cursor = min(target_start + self._preferred_column, target_end)

    def _render(self):
        rows, columns = self._screen.getmaxyx()
        self._screen.erase()
        if rows < 6 or columns < 20:
            self._screen.addstr(0, 0, "Terminal too small for multiline input")
            self._screen.refresh()
            return
        top = 1
        left = 2
        height = rows - 2
        width = columns - 4
        _draw_border(self._screen, top, left, height, width)
        self._screen.attron(curses.A_BOLD)
        self._screen.addstr(top, left + 2, " Multiline input ")
        self._screen.attroff(curses.A_BOLD)
        content_height = height - 3
        content_width = width - 2
        lines, positions = _layout("".join(self._characters), content_width)
        cursor_row, cursor_column = positions[self._cursor]
        scroll = max(0, cursor_row - content_height + 1)
        for index, line in enumerate(lines[scroll : scroll + content_height]):
            self._screen.addnstr(top + 1 + index, left + 1, line, content_width)
        help_text = "Return send | Shift-Return newline | Esc cancel"
        self._screen.addnstr(
            top + height - 2, left + 1, help_text, content_width
        )
        self._screen.move(
            top + 1 + cursor_row - scroll, left + 1 + cursor_column
        )
        self._screen.refresh()


def _draw_border(window, top, left, height, width):
    window.addch(top, left, curses.ACS_ULCORNER)
    window.hline(top, left + 1, curses.ACS_HLINE, width - 2)
    window.addch(top, left + width - 1, curses.ACS_URCORNER)
    window.vline(top + 1, left, curses.ACS_VLINE, height - 2)
    window.vline(top + 1, left + width - 1, curses.ACS_VLINE, height - 2)
    window.addch(top + height - 1, left, curses.ACS_LLCORNER)
    window.hline(top + height - 1, left + 1, curses.ACS_HLINE, width - 2)
    window.addch(top + height - 1, left + width - 1, curses.ACS_LRCORNER)


def _layout(text, width):
    lines = [""]
    positions = [(0, 0)]
    row = 0
    column = 0
    for character in text:
        if character == "\n":
            row += 1
            column = 0
            lines.append("")
        else:
            if column == width:
                row += 1
                column = 0
                lines.append("")
            lines[row] += character
            column += 1
        positions.append((row, column))
    return lines, positions
