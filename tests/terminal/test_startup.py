import re

from clive.constants import STARTUP_LABEL
from clive.terminal.startup import _light_levels
from clive.terminal.startup import settled_startup_row
from clive.terminal.startup import startup_row


ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def test_startup_row_is_centered_and_exact_width():
    width = 41

    visible = ANSI_ESCAPE.sub("", startup_row(width, 0.5))

    assert len(visible) == width
    assert visible.index(STARTUP_LABEL) == (width - len(STARTUP_LABEL)) // 2


def test_scanner_lights_converge_symmetrically():
    width = 41
    label_start = (width - len(STARTUP_LABEL)) // 2
    label_end = label_start + len(STARTUP_LABEL)

    beginning = _light_levels(width, 0.0, label_start, label_end)
    completed = _light_levels(width, 1.0, label_start, label_end)

    assert beginning[0] == beginning[-1] == 0
    assert completed[label_start - 1] == 0
    assert completed[label_end] == 0
    assert completed == list(reversed(completed))


def test_narrow_startup_row_degrades_to_the_label():
    visible = ANSI_ESCAPE.sub("", startup_row(4, 1.0))

    assert visible == STARTUP_LABEL[:4]


def test_settled_startup_row_turns_the_scanner_gray():
    row = settled_startup_row(41)
    visible = ANSI_ESCAPE.sub("", row)

    assert len(visible) == 41
    assert "\x1b[38;2;128;128;128m" in row
    assert "\x1b[48;2;128;128;128m" in row
    assert "255;32;32" not in row
