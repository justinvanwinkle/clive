import io
import os
import termios

import pyte
import pytest

from clive.editing.undo import UndoManager
from clive.terminal.screen import _termios_info
from clive.terminal.screen import TerminalScreen
from clive.tools.server import ToolClient
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool


def test_screen_reads_all_visible_cells_and_bounded_regions(monkeypatch):
    monkeypatch.setenv("COLUMNS", "8")
    monkeypatch.setenv("LINES", "3")
    screen = TerminalScreen(io.StringIO())
    screen.feed(b"first\r\nsecond\x1b[Htop")

    whole = screen.read_region()
    region = screen.read_region(0, 1, 4, 2)

    assert whole["lines"] == ["topst   ", "second  ", "        "]
    assert region["lines"] == ["tops", "seco"]
    assert whole["cursor"] == {"x": 3, "y": 2}
    assert whole["origin"] == "bottom-left"


@pytest.mark.parametrize(
    "text",
    [
        "abcde",
        "abcde\r\nX",
        "abcdeX",
        "abcde\rX",
        "abcde\x1b[31mX",
        "abcde\bX",
        "abcde\x1b[DX",
        "abcde\x1b[2DX",
        "abcde\x1b[99DX",
        "abc\r\x1b[PX",
        "abc\r\x1b[0PX",
        "abc\r\x1b[99PX",
        "abcde\x1b[PX",
        "abcde\x1b[1K",
        "abcde\x1b[1J",
        "abcde\r\n12345\r\nABCDE\r\nX",
    ],
)
def test_screen_controls_match_reference_across_read_chunkings(
    monkeypatch, text
):
    monkeypatch.setenv("COLUMNS", "5")
    monkeypatch.setenv("LINES", "3")
    reference = pyte.Screen(5, 3)
    pyte.Stream(reference).feed(text)
    data = text.encode()
    chunkings = [
        [data],
        [data[i : i + 1] for i in range(len(data))],
        *[(data[:i], data[i:]) for i in range(len(data) + 1)],
    ]
    for chunks in chunkings:
        screen = TerminalScreen(io.StringIO())
        for chunk in chunks:
            screen.feed(chunk)

        result = screen.read_region()

        assert result["lines"] == reference.display, (text, chunks)
        assert result["cursor"] == {
            "x": reference.cursor.x,
            "y": 2 - reference.cursor.y,
        }, (text, chunks)


def test_delete_characters_shifts_styles_with_text(monkeypatch):
    monkeypatch.setenv("COLUMNS", "5")
    monkeypatch.setenv("LINES", "2")
    screen = TerminalScreen(io.StringIO())
    screen.feed(b"\x1b[31mab\x1b[32mcd\x1b[0m\r\x1b[P")

    captured = screen.read_region()

    assert captured["lines"] == ["bcd  ", "     "]
    assert captured["style_runs"] == [
        {"x": 0, "y": 1, "text": "b", "foreground": "ansi-1"},
        {"x": 1, "y": 1, "text": "cd", "foreground": "ansi-2"},
    ]


@pytest.mark.parametrize(
    ("control", "lines", "styled_spans"),
    [
        ("0J", ["abcde", "fg   ", "     "], [(2, 1, "   "), (0, 0, "     ")]),
        ("1J", ["     ", "   ij", "klmno"], [(0, 2, "     "), (0, 1, "   ")]),
        (
            "2J",
            ["     ", "     ", "     "],
            [(0, 2, "     "), (0, 1, "     "), (0, 0, "     ")],
        ),
        (
            "3J",
            ["     ", "     ", "     "],
            [(0, 2, "     "), (0, 1, "     "), (0, 0, "     ")],
        ),
        ("9J", ["abcde", "fghij", "klmno"], []),
        ("0K", ["abcde", "fg   ", "klmno"], [(2, 1, "   ")]),
        ("1K", ["abcde", "   ij", "klmno"], [(0, 1, "   ")]),
        ("2K", ["abcde", "     ", "klmno"], [(0, 1, "     ")]),
        ("3K", ["abcde", "fghij", "klmno"], []),
        ("9K", ["abcde", "fghij", "klmno"], []),
    ],
)
def test_erasure_preserves_cursor_and_applies_current_style(
    monkeypatch, control, lines, styled_spans
):
    monkeypatch.setenv("COLUMNS", "5")
    monkeypatch.setenv("LINES", "3")
    screen = TerminalScreen(io.StringIO())
    screen.feed(b"abcde\r\nfghij\r\nklmno\x1b[2;3H\x1b[31;44m")

    screen.feed(f"\x1b[{control}".encode())

    result = screen.read_region()
    assert result["lines"] == lines
    assert result["cursor"] == {"x": 2, "y": 1}
    assert result["style_runs"] == [
        {
            "x": x,
            "y": y,
            "text": text,
            "foreground": "ansi-1",
            "background": "ansi-4",
        }
        for x, y, text in styled_spans
    ]


@pytest.mark.parametrize(
    ("control", "lines"),
    [
        ("0J", ["abcde", "ABCDE", "     "]),
        ("1J", ["     ", "     ", "klmno"]),
        ("2J", ["     ", "     ", "     "]),
        ("3J", ["     ", "     ", "     "]),
        ("9J", ["abcde", "ABCDE", "klmno"]),
        ("0K", ["abcde", "ABCDE", "klmno"]),
        ("1K", ["abcde", "     ", "klmno"]),
        ("2K", ["abcde", "     ", "klmno"]),
        ("3K", ["abcde", "ABCDE", "klmno"]),
        ("9K", ["abcde", "ABCDE", "klmno"]),
    ],
)
def test_erasure_at_delayed_wrap_keeps_row_width_and_pending_wrap(
    monkeypatch, control, lines
):
    monkeypatch.setenv("COLUMNS", "5")
    monkeypatch.setenv("LINES", "3")
    screen = TerminalScreen(io.StringIO())
    screen.feed(b"abcde\r\nfghij\r\nklmno\x1b[2;1HABCDE")

    screen.feed(f"\x1b[{control}".encode())

    result = screen.read_region()
    assert result["lines"] == lines
    assert result["cursor"] == {"x": 5, "y": 1}
    screen.feed(b"Z")
    assert screen.read_region()["cursor"] == {"x": 1, "y": 0}


def test_termios_info_includes_json_safe_control_characters(monkeypatch):
    monkeypatch.setattr(
        termios,
        "tcgetattr",
        lambda _descriptor: [1, 2, 3, 4, 5, 6, [b"\x03", 4]],
    )

    info = _termios_info(12)

    assert info["control_characters"] == [[3], 4]


def test_tty_info_reports_real_descriptor_settings():
    master, slave = os.openpty()
    try:
        with os.fdopen(os.dup(slave), "w") as stream:
            settings = termios.tcgetattr(stream.fileno())
            info = TerminalScreen(stream).info()

            stdout = info["descriptors"]["stdout"]
            assert stdout["isatty"] is True
            assert stdout["file_descriptor"] == stream.fileno()
            assert stdout["tty_name"] == os.ttyname(stream.fileno())
            assert stdout["termios"] == {
                "input_flags": settings[0],
                "output_flags": settings[1],
                "control_flags": settings[2],
                "local_flags": settings[3],
                "input_baud": settings[4],
                "output_baud": settings[5],
                "control_characters": [
                    list(value) if isinstance(value, bytes) else value
                    for value in settings[6]
                ],
            }
            try:
                group = os.tcgetpgrp(stream.fileno())
            except OSError:
                assert "foreground_process_group" not in stdout
            else:
                assert stdout["foreground_process_group"] == group
    finally:
        os.close(master)
        os.close(slave)


def test_tty_info_does_not_invent_termios_for_regular_files(tmp_path):
    with (tmp_path / "output.txt").open("w") as stream:
        info = TerminalScreen(stream).info()

        stdout = info["descriptors"]["stdout"]
        assert stdout["file_descriptor"] == stream.fileno()
        assert stdout["isatty"] is False
        assert "termios" not in stdout
        assert "foreground_process_group" not in stdout
        assert "termios" not in info


def test_screen_captures_ansi_style_runs(monkeypatch):
    monkeypatch.setenv("COLUMNS", "12")
    monkeypatch.setenv("LINES", "2")
    screen = TerminalScreen(io.StringIO())
    screen.feed(
        b"plain \x1b[38;2;152;195;121;1mgreen\x1b[22;39m \x1b[48;5;17;4mblue"
    )

    captured = screen.read_region()

    assert captured["style_runs"] == [
        {
            "x": 6,
            "y": 1,
            "text": "green",
            "foreground": "#98C379",
            "bold": True,
        },
        {
            "x": 0,
            "y": 0,
            "text": "blue",
            "background": "index-17",
            "underline": True,
        },
    ]


@pytest.mark.parametrize(
    "region",
    [{"x": 0}, {"x": 0, "y": 0, "width": 8, "height": 4}],
    ids=["partial", "out-of-range"],
)
def test_screen_rejects_partial_or_out_of_range_regions(monkeypatch, region):
    monkeypatch.setenv("COLUMNS", "8")
    monkeypatch.setenv("LINES", "3")
    screen = TerminalScreen(io.StringIO())

    result = screen.read_region(**region)
    assert result["status"] == "error"


def test_terminal_tools_are_callable_by_the_model(tmp_path, monkeypatch):
    monkeypatch.setenv("COLUMNS", "6")
    monkeypatch.setenv("LINES", "2")
    screen = TerminalScreen(io.StringIO())
    screen.feed(b"hello")
    server = make_builtin_server(
        tmp_path, UndoManager(tmp_path / "undo"), terminal_screen=screen
    )
    client = ToolClient(server)

    arguments = {"expect": {"expected_lines": 1000}}
    captured = run_tool(client, "read_screen", arguments)
    info = run_tool(client, "tty_info", arguments)
    invalid_region = run_tool(client, "read_screen", {**arguments, "x": 0})

    assert not captured.failed
    assert captured.details is not None
    assert captured.details["lines"] == ["hello ", "      "]
    assert not info.failed
    assert info.details is not None
    assert info.details["dimensions"] == {"columns": 6, "rows": 2}
    assert info.details["screen_capture"]["source"] == "clive output mirror"
    assert invalid_region.failed
    assert invalid_region.details is not None
    assert invalid_region.details["status"] == "error"
