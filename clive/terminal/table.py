from clive.constants import TABLE_ALIGN_CENTER
from clive.constants import TABLE_ALIGN_LEFT
from clive.constants import TABLE_ALIGN_RIGHT
from clive.terminal.width import character_width

_DELIMITER_CHARACTERS = frozenset("|:- \t")


class StreamingTable:
    """A table redrawn whole as rows arrive, for columns known up front."""

    def __init__(self, *, max_width, columns=(), alignments=()):
        self._max_width = max_width
        self._columns = [str(column) for column in columns]
        self._alignments = list(alignments)
        self._rows = []

    def append_row(self, values):
        """Add one row of cells; extra cells add unnamed columns."""
        while len(self._columns) < len(values):
            self._columns.append("")
        self._rows.append(list(values))

    def render(self):
        """The whole table as it stands; ValueError if it cannot fit."""
        rows = [
            row + [None] * (len(self._columns) - len(row)) for row in self._rows
        ]
        return render_table(
            self._columns,
            rows,
            max_width=self._max_width,
            alignments=self._alignments,
        )


def split_pipe_row(line):
    """The trimmed cells of one pipe table line.

    Leading and trailing pipes are optional, and `\\|` is a literal pipe
    inside a cell rather than a separator.
    """
    text = line.strip()
    cells = []
    cell = []
    index = 0
    while index < len(text):
        character = text[index]
        if character == "\\" and text.startswith("|", index + 1):
            cell.append("|")
            index += 2
            continue
        if character == "|":
            cells.append("".join(cell).strip())
            cell = []
        else:
            cell.append(character)
        index += 1
    cells.append("".join(cell).strip())
    if text.startswith("|"):
        cells = cells[1:]
    if text.endswith("|") and not text.endswith("\\|") and cells:
        cells = cells[:-1]
    return cells


def pipe_alignments(line):
    """Column alignments a delimiter row states, or None if it is not one.

    A delimiter row contains a pipe, and each of its cells is hyphens
    with an optional colon at either end. A colon on the left, the
    right, or both aligns the column that way; none leaves it automatic.
    """
    if "|" not in line:
        return None
    alignments = []
    for cell in split_pipe_row(line):
        hyphens = cell.removeprefix(":").removesuffix(":")
        if not hyphens or hyphens.strip("-"):
            return None
        left = cell.startswith(":")
        right = cell.endswith(":")
        if left and right:
            alignments.append(TABLE_ALIGN_CENTER)
        elif right:
            alignments.append(TABLE_ALIGN_RIGHT)
        elif left:
            alignments.append(TABLE_ALIGN_LEFT)
        else:
            alignments.append(None)
    return alignments or None


def could_be_delimiter(partial_line):
    """Whether more text could still complete a delimiter row."""
    return set(partial_line) <= _DELIMITER_CHARACTERS


def render_table(columns, rows, *, max_width, alignments=()):
    """Draw an ASCII table fitted to max_width.

    alignments gives each column a TABLE_ALIGN_* constant or None; a
    column without an explicit alignment right-aligns numbers
    and left-aligns everything else. A table without rows draws only its
    header.
    """
    column_count = len(columns)
    if not column_count:
        message = "a table needs at least one column"
        raise ValueError(message)
    texts = []
    for row in rows:
        texts.append([_cell_text(value) for value in row])
    natural_widths = []
    minimum_widths = []
    for index, column in enumerate(columns):
        values = [column, *(row[index] for row in texts)]
        natural_width = 0
        widest_character = 1
        for value in values:
            for line in value.split("\n"):
                natural_width = max(natural_width, display_width(line))
            for character in value:
                widest_character = max(
                    widest_character, character_width(character)
                )
        natural_widths.append(natural_width)
        minimum_widths.append(widest_character)
    widths = _fit_widths(natural_widths, minimum_widths, max_width)
    explicit = [
        *alignments[:column_count],
        *([None] * max(0, column_count - len(alignments))),
    ]
    numeric = []
    for index in range(column_count):
        is_numeric = all(
            row[index] is None or _is_number(row[index]) for row in rows
        )
        numeric.append(is_numeric)
    border = "+" + "+".join("-" * (width + 2) for width in widths) + "+"
    lines = [border]
    header_alignments = [
        alignment or TABLE_ALIGN_LEFT for alignment in explicit
    ]
    lines.extend(_render_row(columns, widths, header_alignments))
    lines.append(border)
    if not rows:
        return "\n".join(lines)
    for row, row_text in zip(rows, texts, strict=True):
        row_alignments = []
        for index, alignment in enumerate(explicit):
            if alignment is None:
                is_number = numeric[index] and row[index] is not None
                alignment = TABLE_ALIGN_RIGHT if is_number else TABLE_ALIGN_LEFT
            row_alignments.append(alignment)
        lines.extend(_render_row(row_text, widths, row_alignments))
    lines.append(border)
    return "\n".join(lines)


def display_width(text):
    return sum(character_width(character) for character in text)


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
        shrinkable = [
            index
            for index, width in enumerate(widths)
            if width > minimum_widths[index]
        ]
        widest = max(shrinkable, key=lambda index: widths[index])
        widths[widest] -= 1
    return widths


def _render_row(values, widths, alignments):
    wrapped = [
        wrap_display(value, width)
        for value, width in zip(values, widths, strict=True)
    ]
    height = max(len(lines) for lines in wrapped)
    rendered = []
    for line_index in range(height):
        cells = []
        for lines, width, alignment in zip(
            wrapped, widths, alignments, strict=True
        ):
            line = lines[line_index] if line_index < len(lines) else ""
            cells.append(_aligned(line, width, alignment))
        rendered.append("| " + " | ".join(cells) + " |")
    return rendered


def _aligned(line, width, alignment):
    free = width - display_width(line)
    if alignment == TABLE_ALIGN_RIGHT:
        return f"{' ' * free}{line}"
    if alignment == TABLE_ALIGN_CENTER:
        before = free // 2
        return f"{' ' * before}{line}{' ' * (free - before)}"
    return f"{line}{' ' * free}"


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
        columns = character_width(character)
        if used + columns > width:
            return index
        used += columns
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
