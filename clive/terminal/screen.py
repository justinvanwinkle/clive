import fcntl
import locale
import os
import platform
import shutil
import struct
import sys
import termios
import threading
from contextlib import suppress

from clive.terminal.sequences import TerminalSequences
from clive.terminal.width import character_width

# SGR parameters that set, and those that clear, style flag positions.
_SGR_FLAGS = {1: 2, 2: 3, 3: 4, 4: 5, 5: 6, 7: 7, 8: 8, 9: 9}
_SGR_RESETS = {
    22: (2, 3),
    23: (4,),
    24: (5,),
    25: (6,),
    27: (7,),
    28: (8,),
    29: (9,),
}


def _read_error(reason):
    return {"status": "error", "reason": reason}


class TerminalScreen:
    """Mirror bytes Clive writes so tools can inspect the visible screen."""

    def __init__(self, stream=None):
        self._stream = stream or sys.stdout
        self._lock = threading.Lock()
        self._sequences = TerminalSequences()
        self._rows = 0
        self._columns = 0
        self._cells = []
        self._styles = []
        self._style = _default_style()
        self._row = 0
        self._column = 0
        self._saved_cursor = (0, 0)
        self._line_feed_returns = False
        self._resize()

    def feed(self, data):
        self._feed(data, line_feed_returns=False)

    def feed_command_output(self, data):
        self._feed(data, line_feed_returns=True)

    def _feed(self, data, line_feed_returns):
        with self._lock:
            self._resize()
            self._line_feed_returns = line_feed_returns
            try:
                for token, escape in self._sequences.feed(data):
                    if escape:
                        self._control(token)
                    else:
                        for character in token:
                            self._character(character)
            finally:
                self._line_feed_returns = False

    def output_cursor(self):
        with self._lock:
            self._resize()
            last_column = self._columns - 1
            return min(self._column, last_column), self._column > last_column

    def read_region(self, x=None, y=None, width=None, height=None):
        with self._lock:
            self._resize()
            if x is None and y is None and width is None and height is None:
                x, y = 0, 0
                width, height = self._columns, self._rows
            if x is None or y is None or width is None or height is None:
                return _read_error("a region needs x, y, width, and height")
            values = (x, y, width, height)
            if any(type(value) is not int for value in values):
                return _read_error(
                    "region coordinates and size must be integers"
                )
            if x < 0 or width <= 0 or x + width > self._columns:
                return _read_error("horizontal region is outside the screen")
            if y < 0 or height <= 0 or y + height > self._rows:
                return _read_error("vertical region is outside the screen")
            top = self._rows - y - height
            bottom = self._rows - y
            lines = [
                "".join(row[x : x + width]) for row in self._cells[top:bottom]
            ]
            style_runs = self._style_runs(x, width, top, bottom)
            return {
                "status": "ok",
                "source": "clive output mirror",
                "scope": "visible cells written since Clive started",
                "origin": "bottom-left",
                "x": x,
                "y": y,
                "width": width,
                "height": height,
                "lines": lines,
                "style_runs": style_runs,
                "cursor": {"x": self._column, "y": self._rows - self._row - 1},
            }

    def info(self):
        descriptors = {
            name: _descriptor_info(stream)
            for name, stream in (
                ("stdin", sys.stdin),
                ("stdout", self._stream),
                ("stderr", sys.stderr),
            )
        }
        for descriptor_info in descriptors.values():
            descriptor = descriptor_info.get("file_descriptor")
            if descriptor is None or not descriptor_info["isatty"]:
                continue
            descriptor_info["termios"] = _termios_info(descriptor)
            with suppress(OSError):
                descriptor_info["foreground_process_group"] = os.tcgetpgrp(
                    descriptor
                )
        size = _terminal_dimensions(self._stream)
        environment_names = (
            "TERM",
            "COLORTERM",
            "TERM_PROGRAM",
            "TERM_PROGRAM_VERSION",
            "LANG",
            "LC_ALL",
            "SHELL",
            "TMUX",
            "STY",
            "KITTY_WINDOW_ID",
            "WEZTERM_PANE",
            "WT_SESSION",
        )
        environment = {
            name: os.environ[name]
            for name in environment_names
            if name in os.environ
        }
        try:
            encoding = self._stream.encoding
        except AttributeError:
            encoding = None
        result = {
            "platform": platform.platform(),
            "encoding": encoding,
            "locale_encoding": locale.getencoding(),
            "dimensions": size,
            "descriptors": descriptors,
            "process": {
                "pid": os.getpid(),
                "process_group": os.getpgrp(),
                "session": os.getsid(0),
            },
            "environment": environment,
            "screen_capture": {
                "source": "clive output mirror",
                "scope": "visible cells written since Clive started",
            },
        }
        descriptor = _fileno(self._stream)
        if descriptor is not None and _isatty(self._stream):
            with suppress(OSError):
                result["process"]["foreground_process_group"] = os.tcgetpgrp(
                    descriptor
                )
            result["termios"] = _termios_info(descriptor)
        return result

    def _resize(self):
        size = shutil.get_terminal_size(fallback=(80, 24))
        columns, rows = size.columns, size.lines
        if (rows, columns) == (self._rows, self._columns):
            return
        cells = [[" "] * columns for _ in range(rows)]
        styles = [[_default_style()] * columns for _ in range(rows)]
        old_rows = self._cells[-rows:]
        old_styles = self._styles[-rows:]
        row_offset = rows - len(old_rows)
        for index, old_row in enumerate(old_rows):
            cells[row_offset + index][: min(columns, len(old_row))] = old_row[
                :columns
            ]
            styles[row_offset + index][: min(columns, len(old_row))] = (
                old_styles[index][:columns]
            )
        self._cells = cells
        self._styles = styles
        self._rows = rows
        self._columns = columns
        cursor_offset = row_offset if old_rows else 0
        self._row = min(rows - 1, max(0, self._row + cursor_offset))
        self._column = min(columns - 1, self._column)

    def _character(self, character):
        if character == "\n":
            if self._line_feed_returns:
                self._column = 0
            self._line_feed()
            return
        if character == "\r":
            self._column = 0
            return
        if character == "\b":
            self._move_left(1)
            return
        if character == "\t":
            self._column = min(self._columns - 1, (self._column // 8 + 1) * 8)
            return
        if ord(character) < 32 or character == "\x7f":
            return
        width = character_width(character)
        if width == 0:
            if self._column:
                self._cells[self._row][self._column - 1] += character
            return
        width = min(width, self._columns)
        if self._column + width > self._columns:
            self._column = 0
            self._line_feed()
        self._cells[self._row][self._column] = character
        self._styles[self._row][self._column] = self._style
        if width == 2 and self._column + 1 < self._columns:
            self._cells[self._row][self._column + 1] = " "
            self._styles[self._row][self._column + 1] = self._style
        self._column += width

    def _line_feed(self):
        if self._row < self._rows - 1:
            self._row += 1
            return
        self._cells.pop(0)
        self._cells.append([" "] * self._columns)
        self._styles.pop(0)
        self._styles.append([_default_style()] * self._columns)

    def _move_left(self, count):
        # Delayed wrap uses column == width; movement starts at the last cell.
        column = min(self._column, self._columns - 1)
        self._column = max(0, column - count)

    def _control(self, sequence):
        if sequence in {"\x1b7", "\x1b[s"}:
            self._saved_cursor = (self._row, self._column)
            return
        if sequence in {"\x1b8", "\x1b[u"}:
            self._row, self._column = self._saved_cursor
            return
        if not sequence.startswith("\x1b["):
            return
        final = sequence[-1]
        parameters = sequence[2:-1].lstrip("?")
        values = _parameters(parameters)
        count = values[0] or 1
        if final in {"H", "f"}:
            row = (values[0] or 1) - 1
            column = (values[1] or 1) - 1 if len(values) > 1 else 0
            self._row = min(self._rows - 1, max(0, row))
            self._column = min(self._columns - 1, max(0, column))
        elif final == "A":
            self._row = max(0, self._row - count)
        elif final == "B":
            self._row = min(self._rows - 1, self._row + count)
        elif final == "C":
            self._column = min(self._columns - 1, self._column + count)
        elif final == "D":
            self._move_left(count)
        elif final == "G":
            self._column = min(self._columns - 1, count - 1)
        elif final == "J":
            self._erase_display(values[0])
        elif final == "K":
            self._erase_line(values[0])
        elif final == "P":
            count = min(count, self._columns - self._column)
            row = self._cells[self._row]
            styles = self._styles[self._row]
            del row[self._column : self._column + count]
            del styles[self._column : self._column + count]
            row.extend([" "] * count)
            styles.extend([self._style] * count)
        elif final == "m":
            self._style = _sgr_style(self._style, values)

    def _erase_display(self, mode):
        if mode == 0:
            rows = range(self._row + 1, self._rows)
        elif mode == 1:
            rows = range(self._row)
        elif mode in {2, 3}:
            rows = range(self._rows)
        else:
            return
        if mode in {0, 1}:
            self._erase_line(mode)
        for row in rows:
            self._cells[row] = [" "] * self._columns
            self._styles[row] = [self._style] * self._columns

    def _erase_line(self, mode):
        if mode not in {0, 1, 2}:
            return
        start = self._column if mode == 0 else 0
        end = (
            min(self._column + 1, self._columns) if mode == 1 else self._columns
        )
        self._cells[self._row][start:end] = [" "] * (end - start)
        self._styles[self._row][start:end] = [self._style] * (end - start)

    def _style_runs(self, x, width, top, bottom):
        runs = []
        default = _default_style()
        for row_index in range(top, bottom):
            column = x
            limit = x + width
            while column < limit:
                style = self._styles[row_index][column]
                end = column + 1
                while end < limit and self._styles[row_index][end] == style:
                    end += 1
                if style != default:
                    run = {
                        "x": column,
                        "y": self._rows - row_index - 1,
                        "text": "".join(self._cells[row_index][column:end]),
                    }
                    run.update(_style_result(style))
                    runs.append(run)
                column = end
        return runs


def _parameters(value):
    if not value:
        return [0]
    try:
        values = []
        for item in value.split(";"):
            values.append(int(item) if item else 0)
        return values
    except ValueError:
        return [0]


def _default_style():
    return (None, None, False, False, False, False, False, False, False, False)


def _sgr_style(style, values):
    style = list(style)
    index = 0
    while index < len(values):
        value = values[index]
        if value == 0:
            style = list(_default_style())
        elif value in _SGR_FLAGS:
            style[_SGR_FLAGS[value]] = True
        elif value in _SGR_RESETS:
            for flag in _SGR_RESETS[value]:
                style[flag] = False
        elif 30 <= value <= 37:
            style[0] = f"ansi-{value - 30}"
        elif 90 <= value <= 97:
            style[0] = f"ansi-{value - 90 + 8}"
        elif 40 <= value <= 47:
            style[1] = f"ansi-{value - 40}"
        elif 100 <= value <= 107:
            style[1] = f"ansi-{value - 100 + 8}"
        elif value in {38, 48}:
            color, consumed = _extended_color(values[index + 1 :])
            if color is not None:
                style[0 if value == 38 else 1] = color
            index += consumed
        elif value == 39:
            style[0] = None
        elif value == 49:
            style[1] = None
        index += 1
    return tuple(style)


def _extended_color(values):
    if len(values) >= 2 and values[0] == 5 and 0 <= values[1] <= 255:
        return f"index-{values[1]}", 2
    if len(values) >= 4 and values[0] == 2:
        red, green, blue = values[1:4]
        if all(0 <= value <= 255 for value in (red, green, blue)):
            return f"#{red:02X}{green:02X}{blue:02X}", 4
    return None, 0


def _style_result(style):
    names = (
        "foreground",
        "background",
        "bold",
        "dim",
        "italic",
        "underline",
        "blink",
        "inverse",
        "hidden",
        "strikethrough",
    )
    return {
        name: value for name, value in zip(names, style, strict=True) if value
    }


def _fileno(stream):
    try:
        return stream.fileno()
    except AttributeError, OSError:
        return None


def _isatty(stream):
    try:
        return bool(stream.isatty())
    except AttributeError, OSError:
        return False


def _descriptor_info(stream):
    descriptor = _fileno(stream)
    result = {"isatty": _isatty(stream)}
    if descriptor is None:
        return result
    result["file_descriptor"] = descriptor
    try:
        result["tty_name"] = os.ttyname(descriptor)
        device = os.fstat(descriptor).st_rdev
        result["device"] = {
            "major": os.major(device),
            "minor": os.minor(device),
        }
    except OSError:
        pass
    return result


def _terminal_dimensions(stream):
    descriptor = _fileno(stream)
    size = shutil.get_terminal_size(fallback=(80, 24))
    result = {"columns": size.columns, "rows": size.lines}
    if descriptor is None:
        return result
    try:
        rows, columns, pixel_width, pixel_height = struct.unpack(
            "HHHH", fcntl.ioctl(descriptor, termios.TIOCGWINSZ, b"\0" * 8)
        )
        result.update({"columns": columns, "rows": rows})
        if pixel_width or pixel_height:
            result.update({
                "pixel_width": pixel_width,
                "pixel_height": pixel_height,
            })
    except OSError:
        pass
    return result


def _termios_info(descriptor):
    try:
        (
            input_flags,
            output_flags,
            control_flags,
            local_flags,
            speed_in,
            speed_out,
            control_characters,
        ) = termios.tcgetattr(descriptor)
    except termios.error as error:
        return {"error": str(error)}
    characters = []
    for value in control_characters:
        characters.append(list(value) if isinstance(value, bytes) else value)
    return {
        "input_flags": input_flags,
        "output_flags": output_flags,
        "control_flags": control_flags,
        "local_flags": local_flags,
        "input_baud": speed_in,
        "output_baud": speed_out,
        "control_characters": characters,
    }
