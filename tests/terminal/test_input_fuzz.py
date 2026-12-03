import hashlib
import os
import pty
import random
import select
import subprocess
import sys
import time

import pytest

from clive.completion import default_engine
from clive.constants import EOF_KEY
from clive.input_history import InputHistory
from clive.terminal.input import TerminalEditor
from clive.terminal.paste import PasteReader


class RecordingRenderer:
    def __init__(self):
        self.renders = []
        self.submissions = []
        self.cancelled = False

    def render(self, text, cursor, suggestions=()):
        del suggestions
        self.renders.append((text, cursor))

    def submit(self, submission):
        self.submissions.append(submission)

    def cancel(self):
        self.cancelled = True


def make_editor():
    renderer = RecordingRenderer()
    editor = TerminalEditor(
        "",
        renderer,
        completion_engine=default_engine(),
        input_history=InputHistory(),
        stop=None,
        terminal_input=object(),
        input_poll_seconds=0.01,
        escape_sequence_seconds=0.01,
    )
    return editor, renderer


def submit_paste(editor, payload):
    assert editor._handle_key("PASTE_START", editor._terminal_input) is None
    for character in payload:
        assert editor._handle_key(character, editor._terminal_input) is None
    assert editor._handle_key("PASTE_END", editor._terminal_input) is None
    return editor._handle_key("\r", editor._terminal_input)


def read_until(descriptor, expected):
    output = bytearray()
    deadline = time.monotonic() + 10
    while expected not in output:
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            raise TimeoutError(bytes(output))
        readable, _, _ = select.select([descriptor], [], [], timeout)
        if not readable:
            raise TimeoutError(bytes(output))
        output.extend(os.read(descriptor, 65536))
    return bytes(output)


def write_all(descriptor, value):
    position = 0
    while position < len(value):
        position += os.write(descriptor, value[position:])


def run_real_paste(payload):
    program = """
import hashlib

from clive.completion import default_engine
from clive.input_history import InputHistory
from clive.terminal.input import raw_terminal_input
from clive.terminal.input import TerminalEditor


class SilentRenderer:
    def start_editing(self, _prompt):
        pass

    def render(self, _text, _cursor, _suggestions=()):
        pass

    def submit(self, submission):
        pass

    def cancel(self):
        pass


with raw_terminal_input() as terminal_input:
    print("READY", flush=True)
    value = TerminalEditor(
        "",
        SilentRenderer(),
        completion_engine=default_engine(),
        input_history=InputHistory(),
        stop=None,
        terminal_input=terminal_input,
        input_poll_seconds=0.01,
        escape_sequence_seconds=0.01,
    ).read().text
digest = hashlib.sha256(value.encode()).hexdigest()
print(f"RESULT={len(value)}:{digest}", flush=True)
"""
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-c", program],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
    )
    os.close(slave)
    try:
        output = read_until(master, b"READY")
        keys = b"\x1b[200~" + payload + b"\x1b[201~\r"
        write_all(master, keys)
        output += read_until(master, b"RESULT=")
        process.wait(timeout=10)
        while True:
            readable, _, _ = select.select([master], [], [], 0)
            if not readable:
                break
            try:
                output += os.read(master, 65536)
            except OSError:
                break
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        os.close(master)
    return output


def expected_result(value):
    digest = hashlib.sha256(value).hexdigest().encode()
    return b"RESULT=" + str(len(value.decode())).encode() + b":" + digest


def test_empty_paste_submits_empty_input():
    editor, renderer = make_editor()

    submission = submit_paste(editor, "")
    assert submission.text == ""
    assert renderer.submissions == [submission]


def test_zero_bytes_at_empty_prompt_is_clean_eof():
    editor, renderer = make_editor()

    with pytest.raises(EOFError):
        editor._handle_key(EOF_KEY, editor._terminal_input)

    assert renderer.cancelled


def test_pasted_nul_byte_is_ignored():
    editor, _ = make_editor()

    assert submit_paste(editor, "before\x00after").text == "beforeafter"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (b"STOP LEFT RIGHT PASTE_END", b"STOP LEFT RIGHT PASTE_END"),
        (b"a\r\nb\tc\x00\x07", b"a\n\nb\tc"),
        (b"ab\x1b[DX", b"aXb"),
        (b"discard\x03kept", b"kept"),
        (b"abc\x7fZ", b"abZ"),
        ("a界e\u0301🚀".encode(), "a界e\u0301🚀".encode()),
        (b"", b""),
        (b"before\x00after", b"beforeafter"),
        (b"x" * 500_000, b"x" * 500_000),
    ],
    ids=[
        "key-names",
        "whitespace-controls",
        "cursor",
        "clear",
        "delete",
        "unicode",
        "empty",
        "nul-ignored",
        "half-megabyte",
    ],
)
def test_real_paste_preserves_text_and_editing_controls(payload, expected):
    assert expected_result(expected) in run_real_paste(payload)


def test_paste_during_reverse_search_retains_search_behavior():
    editor, _ = make_editor()
    editor._input_history.add("alpha")
    editor._handle_key("\x12", editor._terminal_input)

    assert submit_paste(editor, "l").text == "alpha"


def test_half_megabyte_paste_is_not_truncated():
    editor, renderer = make_editor()
    payload = "x" * 500_000

    result = submit_paste(editor, payload)

    assert result.text == payload
    assert renderer.renders[-1] == (payload, len(payload))


def test_seeded_random_pastes_match_the_editor_character_policy():
    generator = random.Random(0xC11E)
    alphabet = ["\x00", "\t", "\n", "\r"]
    while len(alphabet) < 256:
        character = chr(generator.randrange(0x110000))
        if not 0xD800 <= ord(character) <= 0xDFFF:
            alphabet.append(character)

    for _ in range(200):
        editor, _ = make_editor()
        payload = "".join(
            generator.choice(alphabet) for _ in range(generator.randrange(513))
        )
        expected = "".join(
            "\n" if character in {"\n", "\r"} else character
            for character in payload
            if character in {"\n", "\r", "\t"} or character.isprintable()
        )

        assert submit_paste(editor, payload).text == expected


@pytest.mark.parametrize(
    ("first_byte", "remaining", "expected"),
    [
        (b"\xff", b"", "\ufffd"),
        (b"\x80", b"", "\ufffd"),
        (b"\xe2", b"\x82", "\ufffd"),
        (b"\xf0", b"(\x8c(", "\ufffd(\ufffd("),
    ],
)
def test_malformed_utf8_does_not_escape_the_input_loop(
    first_byte, remaining, expected
):
    read_descriptor, write_descriptor = os.pipe()
    try:
        os.write(write_descriptor, first_byte + remaining)
    finally:
        os.close(write_descriptor)

    try:
        reader = PasteReader(
            read_descriptor,
            None,
            input_poll_seconds=0.01,
            escape_sequence_seconds=0.01,
        )
        actual = "".join(iter(reader.next_input, EOF_KEY))
        assert actual == expected
    finally:
        os.close(read_descriptor)
