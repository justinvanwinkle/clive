"""Terminal-width table rendering."""

import unicodedata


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
        _wrap_display(value, width)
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


def _wrap_display(text, width):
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


def _character_width(character):
    if unicodedata.combining(character):
        return 0
    if unicodedata.east_asian_width(character) in {"F", "W"}:
        return 2
    return 1
