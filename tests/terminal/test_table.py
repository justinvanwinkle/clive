import pytest

from clive.constants import TABLE_ALIGN_CENTER
from clive.constants import TABLE_ALIGN_LEFT
from clive.constants import TABLE_ALIGN_RIGHT
from clive.terminal.table import display_width
from clive.terminal.table import pipe_alignments
from clive.terminal.table import render_table
from clive.terminal.table import split_pipe_row
from clive.terminal.table import StreamingTable


@pytest.mark.parametrize(
    ("text", "width"),
    [
        ("", 0),
        ("abc", 3),
        ("界", 2),
        ("Ａ", 2),
        ("e\u0301", 1),
        ("a界e\u0301", 4),
    ],
)
def test_display_width_counts_wide_and_combining_characters(text, width):
    assert display_width(text) == width


def test_render_table_formats_headers_rows_and_numbers():
    rendered = render_table(
        ["Name", "Count"], [["alpha", 12], ["beta", 3]], max_width=80
    )

    assert rendered == (
        "+-------+-------+\n"
        "| Name  | Count |\n"
        "+-------+-------+\n"
        "| alpha |    12 |\n"
        "| beta  |     3 |\n"
        "+-------+-------+"
    )


def test_render_table_explicit_alignment_overrides_number_alignment():
    rendered = render_table(
        ["Left", "Mid", "Right"],
        [[7, "b", "c"]],
        max_width=80,
        alignments=[TABLE_ALIGN_LEFT, TABLE_ALIGN_CENTER, TABLE_ALIGN_RIGHT],
    )

    assert rendered.splitlines()[1] == "| Left | Mid | Right |"
    assert rendered.splitlines()[3] == "| 7    |  b  |     c |"


def test_render_table_without_rows_draws_only_the_header():
    rendered = render_table(["a", "b"], [], max_width=80)

    assert rendered == "+---+---+\n| a | b |\n+---+---+"


@pytest.mark.parametrize(
    ("line", "cells"),
    [
        ("| a | b |", ["a", "b"]),
        ("a | b", ["a", "b"]),
        ("|  a  |", ["a"]),
        ("| x \\| y | z |", ["x | y", "z"]),
        ("| a \\|", ["a |"]),
        ("| | b |", ["", "b"]),
    ],
)
def test_split_pipe_row_trims_cells_and_keeps_escaped_pipes(line, cells):
    assert split_pipe_row(line) == cells


@pytest.mark.parametrize(
    ("line", "alignments"),
    [
        (
            "|:--|:-:|--:|---|",
            [TABLE_ALIGN_LEFT, TABLE_ALIGN_CENTER, TABLE_ALIGN_RIGHT, None],
        ),
        ("--- | ---", [None, None]),
        ("|---|", [None]),
        ("---", None),
        ("|:|", None),
        ("| a |", None),
        ("|-x-|", None),
    ],
)
def test_pipe_alignments_reads_delimiter_rows(line, alignments):
    assert pipe_alignments(line) == alignments


def test_streaming_table_rows_extend_and_pad_columns():
    table = StreamingTable(max_width=40, columns=["a", "b"])
    table.append_row(["1"])
    table.append_row(["2", "3", "4"])

    assert table.render().splitlines()[1:6] == [
        "| a | b |   |",
        "+---+---+---+",
        "| 1 |   |   |",
        "| 2 | 3 | 4 |",
        "+---+---+---+",
    ]


def test_render_table_wraps_cells_to_terminal_width():
    rendered = render_table(
        ["Name", "Description"],
        [["alpha", "a long description with several words"]],
        max_width=30,
    )

    assert all(display_width(line) <= 30 for line in rendered.splitlines())
    assert "description" in rendered
    assert "several words" in rendered


def test_render_table_wraps_wide_unicode_and_long_words():
    rendered = render_table(["Value"], [["界界界abcdefgh"]], max_width=10)

    lines = rendered.splitlines()
    assert all(display_width(line) <= 10 for line in lines)
    assert "界界界" in rendered
    assert "abcdefgh" not in rendered
    cell_lines = [line.strip("| ") for line in lines[3:-1]]
    assert "".join(cell_lines) == "界界界abcdefgh"


def test_render_table_preserves_explicit_cell_line_breaks():
    rendered = render_table(["Value"], [["first\nsecond"]], max_width=20)

    assert "| first  |" in rendered
    assert "| second |" in rendered
