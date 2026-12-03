import pytest

from clive.terminal.plain import PlainTextScreen
from clive.terminal.plain import render_terminal_output


@pytest.mark.parametrize(
    ("raw", "plain"),
    [
        ("\x1b[31mred\x1b[0m", "red"),
        pytest.param("\x9b31mred\x9b0m", "red", id="c1-csi"),
        (
            "before\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\",
            "beforelink",
        ),
        ("old\rnew", "new"),
        ("abc\bX", "abX"),
        ("a\tb", "a       b"),
        ("abcdef\rabc\x1b[K", "abc"),
        ("abcd\r\x1b[2C\x1b[@X", "abXcd"),
        ("abcd\r\x1b[1C\x1b[2P", "ad"),
        ("old\nline\x1b[2Jnew", "new"),
        ("abc\x1b[2DXY", "aXY"),
        ("one\ntwo\x1b[1A\rONE", "ONE\ntwo"),
        ("a\x1b[?25lb", "ab"),
        ("a\x1bPignored\x1b\\b", "ab"),
        ("a\x1b(Bb", "ab"),
    ],
)
def test_render_terminal_output(raw, plain):
    assert render_terminal_output(raw) == plain


def test_plain_text_screen_handles_split_utf8_and_escape_sequences():
    screen = PlainTextScreen(auto_cr=True)

    screen.feed(b"\xe2\x82")
    screen.feed(b"\xac \x1b[3")
    screen.feed(b"1mred\x1b[0m")

    assert screen.render() == "€ red"


@pytest.mark.parametrize("control", [b"\x1b]title\x1b\\", b"\x1bPdata\x1b\\"])
def test_plain_screen_discards_control_strings_at_every_split(control):
    data = b"before" + control + b"after"
    for split in range(len(data) + 1):
        screen = PlainTextScreen(auto_cr=True)
        screen.feed(data[:split])
        screen.feed(data[split:])
        assert screen.render() == "beforeafter"


def test_render_terminal_output_simulated_command_acid_test():
    raw = (
        "\x1b]0;Compiling clive-core v0.4.0\x07"
        "\x1b[?25l"
        "\x1b[1;38;2;80;160;255m==> Building clive-core\x1b[0m\n"
        "\x1b[36mDocs: "
        "\x1b]8;;https://clive.sh\x1b\\clive.sh\x1b]8;;\x1b\\\x1b[0m\n"
        "Task 1: [    ] init\n"
        "Task 2: [    ] wait\n"
        "Task 3: [    ] wait\n"
        "\x1b[3A\r"
        "Task 1: [\x1b[33m==\x1b[0m  ] 50%\r"
        "Task 1: [\x1b[32m====\x1b[0m] \x1b[1;32mDONE\x1b[0m in 12ms\x1b[K\n"
        "Task 2: [\x1b[33m==\x1b[0m  ] 50%\r"
        "Task 2: [\x1b[32m====\x1b[0m] \x1b[1;32mDONE\x1b[0m in 34ms\x1b[K\n"
        "Task 3: [\x1b[31m==\x1b[0m  ] \x1b[31mFAILED\x1b[0m\x1b[K\r"
        "Task 3: [\x1b[33m==\x1b[0m  ] \x1b[33mRETRYING\x1b[0m\x1b[K\r"
        "Task 3: [\x1b[32m====\x1b[0m] \x1b[1;32mDONE\x1b[0m in 89ms\x1b[K\n"
        "Target\tArch\tStatus\n"
        "linux\tx86_64\t\x1b[38;5;46mOK\x1b[0m\n"
        "macos\tarm64\t\x1b[38;5;46mOK\x1b[0m\n"
        "Note: wrx\b\bong text\r\x1b[6C\x1b[5P\x1b[6@right \x1b[4Xhere\n"
        "Footer: \x1b7Saving state...\x1b8Saved!\x1b[K\n"
        "\x1b[?25h"
        "\x1b[1;42;30m SUCCESS \x1b[0m 3 tasks finished."
    )
    expected = (
        "==> Building clive-core\n"
        "Docs: clive.sh\n"
        "Task 1: [====] DONE in 12ms\n"
        "Task 2: [====] DONE in 34ms\n"
        "Task 3: [====] DONE in 89ms\n"
        "Target  Arch    Status\n"
        "linux   x86_64  OK\n"
        "macos   arm64   OK\n"
        "Note: right here\n"
        "Footer: Saved!\n"
        " SUCCESS  3 tasks finished."
    )
    assert render_terminal_output(raw) == expected
