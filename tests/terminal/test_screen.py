import io
import json

from clive.editing.undo import UndoManager
from clive.terminal.screen import TerminalScreen
from clive.tools.server import BuiltinToolServer
from clive.tools.server import ToolClient
from clive.tools.shell import DEFAULT_SHELL_TIMEOUT_SECONDS


def test_screen_reads_all_visible_cells_and_bounded_regions(monkeypatch):
    monkeypatch.setenv("COLUMNS", "8")
    monkeypatch.setenv("LINES", "3")
    screen = TerminalScreen(io.StringIO())
    screen.feed("first\r\nsecond\x1b[Htop")

    whole = screen.read({})
    region = screen.read({"x": 0, "y": 1, "width": 4, "height": 2})

    assert whole["lines"] == ["topst   ", "second  ", "        "]
    assert region["lines"] == ["tops", "seco"]
    assert whole["cursor"] == {"x": 3, "y": 2}
    assert whole["origin"] == "bottom-left"


def test_screen_captures_ansi_style_runs(monkeypatch):
    monkeypatch.setenv("COLUMNS", "12")
    monkeypatch.setenv("LINES", "2")
    screen = TerminalScreen(io.StringIO())
    screen.feed(
        "plain \x1b[38;2;152;195;121;1mgreen\x1b[22;39m "
        "\x1b[48;5;17;4mblue"
    )

    captured = screen.read({})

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


def test_screen_rejects_partial_or_out_of_range_regions(monkeypatch):
    monkeypatch.setenv("COLUMNS", "8")
    monkeypatch.setenv("LINES", "3")
    screen = TerminalScreen(io.StringIO())

    assert screen.read({"x": 0})["status"] == "error"
    result = screen.read({"x": 0, "y": 0, "width": 8, "height": 4})
    assert result["status"] == "error"


def test_terminal_tools_are_callable_by_the_model(tmp_path, monkeypatch):
    monkeypatch.setenv("COLUMNS", "6")
    monkeypatch.setenv("LINES", "2")
    screen = TerminalScreen(io.StringIO())
    screen.feed("hello")
    server = BuiltinToolServer(
        tmp_path,
        UndoManager(tmp_path / "undo"),
        tmp_path,
        shell_timeout_seconds=DEFAULT_SHELL_TIMEOUT_SECONDS,
        terminal_screen=screen,
    )
    client = ToolClient(server)

    captured = json.loads(client.call("read_screen", "{}"))
    info = json.loads(client.call("tty_info", "{}"))

    assert captured["lines"] == ["hello ", "      "]
    assert info["dimensions"] == {"columns": 6, "rows": 2}
    assert info["screen_capture"]["source"] == "clive output mirror"
