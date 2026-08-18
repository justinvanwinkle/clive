"""The converging scanner shown when an interactive session starts."""

from clive.constants import DEFAULT_BACKGROUND
from clive.constants import STARTUP_LABEL
from clive.constants import STARTUP_LIGHT_COLORS
from clive.constants import STARTUP_SETTLED_LABEL_COLOR
from clive.constants import STARTUP_SETTLED_LIGHT_COLORS


def startup_row(width, progress):
    """Render one exact-width frame of the startup scanner."""
    return _render_row(
        width,
        progress,
        STARTUP_LIGHT_COLORS,
        (255, 74, 74),
    )


def settled_startup_row(width):
    """Render the gray row left after the scanner has arrived."""
    return _render_row(
        width,
        1.0,
        STARTUP_SETTLED_LIGHT_COLORS,
        STARTUP_SETTLED_LABEL_COLOR,
    )


def _render_row(width, progress, colors, label_color):
    label = STARTUP_LABEL[:width]
    label_start = max(0, (width - len(label)) // 2)
    label_end = label_start + len(label)
    levels = _light_levels(width, progress, label_start, label_end)
    parts = []
    previous = None
    column = 0
    while column < width:
        if column == label_start:
            parts.append(DEFAULT_BACKGROUND)
            red, green, blue = label_color
            parts.append(f"\x1b[38;2;{red};{green};{blue}m")
            parts.append(label)
            parts.append("\x1b[0m")
            previous = None
            column = label_end
            continue
        level = levels[column]
        color = None if level is None else colors[level]
        if color != previous:
            parts.append(
                DEFAULT_BACKGROUND if color is None else _background(color)
            )
            previous = color
        parts.append(" ")
        column += 1
    parts.append("\x1b[0m")
    return "".join(parts)


def _light_levels(width, progress, label_start, label_end):
    levels = [None] * width
    if label_start <= 0 or label_end >= width:
        return levels
    progress = min(1.0, max(0.0, progress))
    left = round(progress * (label_start - 1))
    right = width - 1 - left
    for offset in range(len(STARTUP_LIGHT_COLORS)):
        left_column = left - offset
        right_column = right + offset
        if 0 <= left_column < label_start:
            levels[left_column] = offset
        if label_end <= right_column < width:
            levels[right_column] = offset
    return levels


def _background(color):
    red, green, blue = color
    return f"\x1b[48;2;{red};{green};{blue}m"
