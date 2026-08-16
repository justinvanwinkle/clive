"""Terminal-width table rendering."""

import json
import unicodedata


class StreamingTable:
    def __init__(self, *, max_width):
        self._max_width = max_width
        self._buffer = ""
        self._columns = []
        self._rows = []
        # Everything ever fed, kept so a caller can fall back to the
        # raw text when the table content turns out to be invalid.
        self.raw = ""

    def feed(self, text):
        self._buffer += text
        self.raw += text
        rendered = []
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", maxsplit=1)
            if not line.strip():
                continue
            self._append(line)
            rendered.append(self._render())
        return rendered

    def finish(self):
        if self._buffer.strip():
            self._append(self._buffer)
            self._buffer = ""
        if not self._rows:
            message = "a table needs at least one JSON object"
            raise ValueError(message)
        return self._render()

    def _append(self, line):
        try:
            row = json.loads(line)
        except json.JSONDecodeError as error:
            message = f"invalid table JSONL: {error.msg}"
            raise ValueError(message) from error
        if not isinstance(row, dict):
            message = "each table JSONL line must be a JSON object"
            raise ValueError(message)
        if any(not _is_cell(value) for value in row.values()):
            message = "table values must be JSON scalars"
            raise ValueError(message)
        for column in row:
            if column not in self._columns:
                self._columns.append(column)
        self._rows.append(row)

    def _render(self):
        rows = [
            [row.get(column) for column in self._columns] for row in self._rows
        ]
        return render_table(self._columns, rows, max_width=self._max_width)


def render_table(columns, rows, *, max_width):
    column_count = len(columns)
    if not column_count:
        message = "a table needs at least one column"
        raise ValueError(message)
    texts = [[_cell_text(value) for value in row] for row in rows]
    natural_widths = []
    minimum_widths = []
    for index, column in enumerate(columns):
        values = [column, *(row[index] for row in texts)]
        natural_widths.append(
            max(
                display_width(line)
                for value in values
                for line in value.split("\n")
            )
        )
        widest_character = max(
            (
                _character_width(character)
                for value in values
                for character in value
            ),
            default=1,
        )
        minimum_widths.append(max(1, widest_character))
    widths = _fit_widths(natural_widths, minimum_widths, max_width)
    numeric = [
        all(
            value is None or _is_number(value)
            for value in (row[index] for row in rows)
        )
        for index in range(column_count)
    ]
    border = "+" + "+".join("-" * (width + 2) for width in widths) + "+"
    lines = [border]
    lines.extend(_render_row(columns, widths, [False] * column_count))
    lines.append(border)
    for row, row_text in zip(rows, texts, strict=True):
        align_right = [
            numeric[index] and row[index] is not None
            for index in range(column_count)
        ]
        lines.extend(_render_row(row_text, widths, align_right))
    lines.append(border)
    return "\n".join(lines)


def display_width(text):
    return sum(_character_width(character) for character in text)


def _fit_widths(natural_widths, minimum_widths, max_width):
    overhead = len(natural_widths) * 3 + 1
    budget = max_width - overhead
    if budget < sum(minimum_widths):
        message = "terminal is too narrow for the table columns"
        raise ValueError(message)
    widths = [
        max(minimum, min(width, budget))
        for width, minimum in zip(natural_widths, minimum_widths, strict=True)
    ]
    while sum(widths) > budget:
        widest = max(
            (
                index
                for index, width in enumerate(widths)
                if width > minimum_widths[index]
            ),
            key=lambda index: widths[index],
        )
        widths[widest] -= 1
    return widths


def _render_row(values, widths, align_right):
    wrapped = [
        wrap_display(value, width)
        for value, width in zip(values, widths, strict=True)
    ]
    height = max(len(lines) for lines in wrapped)
    rendered = []
    for line_index in range(height):
        cells = []
        for lines, width, right in zip(
            wrapped, widths, align_right, strict=True
        ):
            line = lines[line_index] if line_index < len(lines) else ""
            padding = " " * (width - display_width(line))
            cells.append(f"{padding}{line}" if right else f"{line}{padding}")
        rendered.append("| " + " | ".join(cells) + " |")
    return rendered


def wrap_display(text, width):
    lines = []
    for paragraph in text.split("\n"):
        if not paragraph:
            lines.append("")
            continue
        remaining = paragraph
        while remaining:
            end = _fitting_end(remaining, width)
            if end == len(remaining):
                lines.append(remaining)
                break
            candidate = remaining[:end]
            word_break = candidate.rfind(" ")
            if word_break > 0:
                lines.append(candidate[:word_break].rstrip())
                remaining = remaining[word_break + 1 :].lstrip()
            else:
                lines.append(candidate)
                remaining = remaining[end:]
    return lines


def _fitting_end(text, width):
    used = 0
    for index, character in enumerate(text):
        character_width = _character_width(character)
        if used + character_width > width:
            return index
        used += character_width
    return len(text)


def _cell_text(value):
    if value is None:
        return ""
    if value is True:
        return "true"
    if value is False:
        return "false"
    return str(value)


def _is_number(value):
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_cell(value):
    return value is None or isinstance(value, str | int | float | bool)


def _character_width(character):
    if unicodedata.combining(character):
        return 0
    if unicodedata.east_asian_width(character) in {"F", "W"}:
        return 2
    return 1
