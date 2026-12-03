import re

from clive.terminal.sequences import TerminalSequences

_FAST_TEXT = re.compile(r"[^\x00-\x09\x0b-\x1f\x7f]*\Z")


class PlainTextScreen:
    def __init__(self, *, auto_cr=False):
        self.lines = [""]
        self.row = 0
        self.col = 0
        self.saved_row = 0
        self.saved_col = 0
        self.auto_cr = auto_cr
        self._sequences = TerminalSequences()

    def _line(self, row):
        missing = row - len(self.lines) + 1
        if missing > 0:
            self.lines.extend([""] * missing)
        return self.lines[row]

    def _put(self, text):
        line = self._line(self.row)
        if self.col == len(line):
            self.lines[self.row] = line + text
        elif self.col == 0 and len(text) >= len(line):
            self.lines[self.row] = text
        elif self.col > len(line):
            padding = " " * (self.col - len(line))
            self.lines[self.row] = line + padding + text
        else:
            end = self.col + len(text)
            self.lines[self.row] = line[: self.col] + text + line[end:]
        self.col += len(text)

    def _csi(self, params, final):
        nums = []
        for part in params.split(";") if params else ():
            digits = "".join(
                character for character in part if character.isdigit()
            )
            nums.append(int(digits) if digits else 0)
        count = nums[0] if nums and nums[0] else 1
        if final == "A":
            self.row = max(0, self.row - count)
        elif final == "B":
            self.row += count
        elif final == "C":
            self.col += count
        elif final == "D":
            self.col = max(0, self.col - count)
        elif final == "E":
            self.row += count
            self.col = 0
        elif final == "F":
            self.row = max(0, self.row - count)
            self.col = 0
        elif final in {"G", "`"}:
            self.col = max(0, count - 1)
        elif final == "d":
            self.row = max(0, count - 1)
        elif final in {"H", "f"}:
            row = nums[0] if nums and nums[0] else 1
            column = nums[1] if len(nums) > 1 and nums[1] else 1
            self.row = max(0, row - 1)
            self.col = max(0, column - 1)
        elif final == "K":
            self._erase_line(nums[0] if nums else 0)
        elif final == "J":
            self._erase_display(nums[0] if nums else 0)
        elif final == "s":
            self.saved_row, self.saved_col = self.row, self.col
        elif final == "u":
            self.row, self.col = self.saved_row, self.saved_col
        elif final == "X":
            self._erase_characters(count)
        elif final == "P":
            self._delete_characters(count)
        elif final == "@":
            self._insert_characters(count)

    def _erase_line(self, mode):
        line = self._line(self.row)
        if mode == 0:
            self.lines[self.row] = line[: self.col]
        elif mode == 1:
            end = min(self.col + 1, len(line))
            self.lines[self.row] = (" " * end) + line[end:]
        else:
            self.lines[self.row] = ""

    def _erase_display(self, mode):
        if mode == 0:
            self.lines[self.row] = self._line(self.row)[: self.col]
            del self.lines[self.row + 1 :]
        elif mode == 1:
            for index in range(self.row):
                self.lines[index] = ""
            line = self._line(self.row)
            end = min(self.col + 1, len(line))
            self.lines[self.row] = (" " * end) + line[end:]
        else:
            self.lines = [""]
            self.row = 0
            self.col = 0

    def _erase_characters(self, count):
        line = self._line(self.row)
        if self.col < len(line):
            end = min(self.col + count, len(line))
            spaces = " " * (end - self.col)
            self.lines[self.row] = line[: self.col] + spaces + line[end:]

    def _delete_characters(self, count):
        line = self._line(self.row)
        if self.col < len(line):
            self.lines[self.row] = line[: self.col] + line[self.col + count :]

    def _insert_characters(self, count):
        line = self._line(self.row)
        if self.col <= len(line):
            spaces = " " * count
            self.lines[self.row] = line[: self.col] + spaces + line[self.col :]
        else:
            spaces = " " * (self.col - len(line) + count)
            self.lines[self.row] = line + spaces

    def _escape(self, code):
        if code == "7":
            self.saved_row, self.saved_col = self.row, self.col
        elif code == "8":
            self.row, self.col = self.saved_row, self.saved_col
        elif code == "M":
            self.row = max(0, self.row - 1)
        elif code == "c":
            self.lines = [""]
            self.row = 0
            self.col = 0

    def feed(self, data):
        for token, escape in self._sequences.feed(data):
            if escape:
                if token.startswith("\x1b[") and token[2] != "?":
                    self._csi(token[2:-1], token[-1])
                elif len(token) == 2:
                    self._escape(token[1])
            elif token == "\n":
                if self.auto_cr:
                    self.col = 0
                self.row += 1
                self._line(self.row)
            elif token == "\r":
                self.col = 0
            elif token == "\t":
                self.col = (self.col // 8 + 1) * 8
            elif token == "\b":
                self.col = max(0, self.col - 1)
            else:
                self._put(token)

    def render(self):
        self._sequences.discard_partial()
        lines = [line.rstrip() for line in self.lines]
        while lines and not lines[-1]:
            lines.pop()
        return "\n".join(lines)


def render_terminal_output(data):
    if isinstance(data, str) and "\x9b" not in data:
        normalized = data.replace("\r\n", "\n")
        if _FAST_TEXT.fullmatch(normalized):
            return "\n".join(
                line.rstrip() for line in normalized.split("\n")
            ).rstrip("\n")
    screen = PlainTextScreen(auto_cr=True)
    screen.feed(data)
    return screen.render()
