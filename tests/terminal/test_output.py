import io

from clive.terminal.output import filtered_terminal_output
from clive.terminal.output import FilteredTerminalOutput
from clive.terminal.output import UrxvtOutputFilter


def test_urxvt_filter_converts_truecolor_and_removes_unsupported_modes():
    output_filter = UrxvtOutputFilter()
    value = (
        b"\x1b[?2026h\x1b[38;2;86;182;194;48;2;24;24;24mtext"
        b"\x1b[?2026l\x1b[>1u\x1b[?2004h\x1b[<u"
    )

    output = output_filter.feed(value)

    assert b"38;2" not in output
    assert b"48;2" not in output
    assert b"38;5" in output
    assert b"48;5" in output
    assert b"2026" not in output
    assert b">1u" not in output
    assert b"[<u" not in output
    assert output.endswith(b"\x1b[?2004h")


def test_urxvt_filter_handles_a_control_sequence_split_across_writes():
    output_filter = UrxvtOutputFilter()

    first = output_filter.feed(b"before\x1b[38;2;86;")
    second = output_filter.feed(b"182;194mafter")

    assert first == b"before"
    assert second.startswith(b"\x1b[38;5;")
    assert second.endswith(b"mafter")


def test_filtered_terminal_output_exposes_filter_to_renderer():
    stream = io.StringIO()
    output_filter = UrxvtOutputFilter()

    with filtered_terminal_output(stream, output_filter):
        import sys

        assert isinstance(sys.stdout, FilteredTerminalOutput)
        assert sys.stdout.terminal_output_filter is output_filter
        print("\x1b[38;2;86;182;194mtext", end="")

    assert "38;2" not in stream.getvalue()
    assert "38;5" in stream.getvalue()
