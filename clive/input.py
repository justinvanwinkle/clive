import curses
import os
import select
import shutil
import sys
import termios
import tty
import unicodedata

_HISTORY = []


def add_history(value):
    _HISTORY.append(value)


def read_input(prompt):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return input(prompt)
    return TerminalEditor(prompt).read()


class TerminalEditor:
    def __init__(self, prompt):
        self._prompt = prompt.replace("\x01", "").replace("\x02", "")
        self._prompt_columns = 2
        self._characters = []
        self._cursor = 0
        self._cursor_row = 0
        self._history_index = len(_HISTORY)
        self._draft = ""
        self._is_pasting = False

    def read(self):
        input_descriptor = sys.stdin.fileno()
        sys.stdout.flush()
        curses.setupterm(fd=sys.stdout.fileno())
        previous_settings = termios.tcgetattr(input_descriptor)
        tty.setraw(input_descriptor)
        _write("\x1b[>1u\x1b[?2004h")
        try:
            self._render()
            while True:
                key = self._read_key(input_descriptor)
                result = self._handle_key(key)
                if result is not None:
                    return result
        finally:
            _write("\x1b[?2004l\x1b[<u")
            termios.tcsetattr(
                input_descriptor, termios.TCSADRAIN, previous_settings
            )

    def _read_key(self, descriptor):
        character = os.read(descriptor, 1)
        if not character:
            return "EOF"
        if character != b"\x1b":
            return _decode_character(descriptor, character)
        sequence = _read_escape_sequence(descriptor)
        return {
            b"[200~": "PASTE_START",
            b"[201~": "PASTE_END",
            b"[13;2u": "SHIFT_RETURN",
            b"[27;2;13~": "SHIFT_RETURN",
            b"\r": "SHIFT_RETURN",
            b"[A": "UP",
            b"[B": "DOWN",
            b"[C": "RIGHT",
            b"[D": "LEFT",
            b"[H": "HOME",
            b"[F": "END",
            b"[3~": "DELETE",
        }.get(sequence, _decode_csi_u_key(sequence))

    def _handle_key(self, key):
        if key == "PASTE_START":
            self._is_pasting = True
            return None
        if key == "PASTE_END":
            self._is_pasting = False
            self._render()
            return None
        if key == "SHIFT_RETURN":
            self._insert("\n")
            return None
        if key == "\n":
            self._insert("\n", render=not self._is_pasting)
            return None
        if key == "\r":
            if self._is_pasting:
                self._insert("\n", render=False)
                return None
            return self._submit()
        if key in {"\x03", "ESCAPE"}:
            self._cancel()
            raise KeyboardInterrupt
        if key in {"\x04", "EOF"}:
            if not self._characters:
                self._cancel()
                raise EOFError
            self._delete_at_cursor()
            return None
        if key in {"\x08", "\x7f"}:
            self._delete_before_cursor()
            return None
        if key == "DELETE":
            self._delete_at_cursor()
            return None
        if key == "LEFT":
            self._cursor = max(0, self._cursor - 1)
            self._render()
            return None
        if key == "RIGHT":
            self._cursor = min(len(self._characters), self._cursor + 1)
            self._render()
            return None
        if key == "UP":
            self._move_history(-1)
            return None
        if key == "DOWN":
            self._move_history(1)
            return None
        if key in {"HOME", "\x01"}:
            self._cursor = 0
            self._render()
            return None
        if key in {"END", "\x05"}:
            self._cursor = len(self._characters)
            self._render()
            return None
        if key == "\x0b":
            del self._characters[self._cursor :]
            self._render()
            return None
        if key == "\x15":
            del self._characters[: self._cursor]
            self._cursor = 0
            self._render()
            return None
        if isinstance(key, str) and (key.isprintable() or key == "\t"):
            self._insert(key, render=not self._is_pasting)
        return None

    def _insert(self, value, *, render=True):
        self._characters[self._cursor : self._cursor] = value
        self._cursor += len(value)
        if render:
            self._render()

    def _delete_before_cursor(self):
        if not self._cursor:
            return
        self._cursor -= 1
        del self._characters[self._cursor]
        self._render()

    def _delete_at_cursor(self):
        if self._cursor == len(self._characters):
            return
        del self._characters[self._cursor]
        self._render()

    def _move_history(self, direction):
        next_index = self._history_index + direction
        if next_index < 0 or next_index > len(_HISTORY):
            return
        if self._history_index == len(_HISTORY):
            self._draft = "".join(self._characters)
        self._history_index = next_index
        value = (
            self._draft if next_index == len(_HISTORY) else _HISTORY[next_index]
        )
        self._characters = list(value)
        self._cursor = len(self._characters)
        self._render()

    def _submit(self):
        value = "".join(self._characters)
        self._cursor = len(self._characters)
        self._render()
        _write("\r\n")
        return value

    def _cancel(self):
        self._return_to_origin()
        _put_cap("ed", b"\x1b[J")

    def _render(self):
        self._return_to_origin()
        _put_cap("ed", b"\x1b[J")
        text = "".join(self._characters)
        _write(self._prompt)
        _write(text.replace("\n", "\r\n"))
        columns = shutil.get_terminal_size().columns
        end_row, _ = _screen_position(text, columns, self._prompt_columns)
        cursor_row, cursor_column = _screen_position(
            text[: self._cursor], columns, self._prompt_columns
        )
        if end_row > cursor_row:
            _move_up(end_row - cursor_row)
        _write("\r")
        _move_right(cursor_column)
        self._cursor_row = cursor_row

    def _return_to_origin(self):
        if self._cursor_row:
            _move_up(self._cursor_row)
        _write("\r")


def _read_escape_sequence(descriptor):
    sequence = b""
    while True:
        readable, _, _ = select.select([descriptor], [], [], 0.03)
        if not readable:
            return sequence
        character = os.read(descriptor, 1)
        sequence += character
        if character.isalpha() or character in {b"~", b"\r", b"\n"}:
            return sequence


def _decode_character(descriptor, first_byte):
    first = first_byte[0]
    if first < 0x80:
        return first_byte.decode()
    if first < 0xE0:
        remaining = 1
    elif first < 0xF0:
        remaining = 2
    else:
        remaining = 3
    return (first_byte + os.read(descriptor, remaining)).decode("utf-8")


def _decode_csi_u_key(sequence):
    if not sequence.startswith(b"[") or not sequence.endswith(b"u"):
        return "ESCAPE"
    fields = sequence[1:-1].split(b";")
    try:
        codepoint = int(fields[0].split(b":", maxsplit=1)[0])
        modifiers = int(fields[1].split(b":", maxsplit=1)[0]) - 1
    except IndexError, ValueError:
        return "ESCAPE"
    if codepoint == 13 and modifiers & 1:
        return "SHIFT_RETURN"
    if modifiers & 4 and 64 <= codepoint <= 127:
        return chr(codepoint & 0x1F)
    try:
        return chr(codepoint)
    except ValueError:
        return "ESCAPE"


def _screen_position(text, columns, prompt_columns):
    row = 0
    column = prompt_columns
    for character in text:
        if character == "\n":
            row += 1
            column = 0
            continue
        width = _character_width(character)
        if column + width > columns:
            row += 1
            column = 0
        column += width
    return row, column


def _character_width(character):
    if unicodedata.combining(character):
        return 0
    if unicodedata.east_asian_width(character) in {"F", "W"}:
        return 2
    return 1


def _put_cap(name, fallback):
    capability = curses.tigetstr(name) or fallback
    _write(capability)


def _move_up(lines):
    capability = curses.tigetstr("cuu")
    if capability is not None:
        _write(curses.tparm(capability, lines))
        return
    for _ in range(lines):
        _put_cap("cuu1", b"\x1b[A")


def _move_right(columns):
    if not columns:
        return
    capability = curses.tigetstr("cuf")
    if capability is not None:
        _write(curses.tparm(capability, columns))
        return
    for _ in range(columns):
        _put_cap("cuf1", b"\x1b[C")


def _write(value):
    data = value.encode() if isinstance(value, str) else value
    os.write(sys.stdout.fileno(), data)
