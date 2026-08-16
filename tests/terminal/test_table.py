import pytest

from clive.terminal.table import display_width
from clive.terminal.table import render_table
from clive.terminal.table import StreamingTable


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

    assert all(display_width(line) <= 10 for line in rendered.splitlines())
    assert "界界界" in rendered
    assert "abcdefgh" not in rendered


def test_render_table_preserves_explicit_cell_line_breaks():
    rendered = render_table(["Value"], [["first\nsecond"]], max_width=20)

    assert "| first  |" in rendered
    assert "| second |" in rendered


def test_streaming_table_rerenders_after_each_jsonl_object():
    table = StreamingTable(max_width=40)

    assert table.feed('{"Name":"alpha","Count":2') == []
    first = table.feed("}\n")[-1]
    second = table.feed('{"Name":"beta","Status":"ready"}\n')[-1]

    assert "| Name  | Count |" in first
    assert "| alpha |     2 |" in first
    assert "| Name  | Count | Status |" in second
    assert "| beta  |       | ready  |" in second


def test_streaming_table_finishes_trailing_json_object_without_newline():
    table = StreamingTable(max_width=30)
    table.feed('{"Name":"alpha"}')

    rendered = table.finish()

    assert "| alpha |" in rendered


def test_streaming_table_rejects_non_object_lines():
    table = StreamingTable(max_width=30)

    with pytest.raises(ValueError, match="JSON object"):
        table.feed('["not", "an", "object"]\n')
