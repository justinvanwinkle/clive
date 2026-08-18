import hashlib
import os
import pty
import random
import select
import subprocess
import sys
import time

import pytest

from clive.constants import EOF_KEY
from clive.terminal.input import _decode_character
from clive.terminal.input import TerminalEditor


class RecordingRenderer:
    def __init__(self):
        self.renders = []
        self.submissions = []
        self.cancelled = False

    def render(self, text, cursor):
        self.renders.append((text, cursor))

    def submit(self, *, defer):
        self.submissions.append(defer)

    def cancel(self):
        self.cancelled = True


def make_editor():
    renderer = RecordingRenderer()
    editor = TerminalEditor(
        "",
        renderer,
        defer_submission=False,
        stop=None,
        terminal_input=object(),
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

from clive.terminal.input import raw_terminal_input
from clive.terminal.input import TerminalEditor


class SilentRenderer:
    def start_editing(self, _prompt):
        pass

    def render(self, _text, _cursor):
        pass

    def submit(self, *, defer):
        assert not defer

    def cancel(self):
        pass


with raw_terminal_input() as terminal_input:
    print("READY", flush=True)
    value = TerminalEditor(
        "",
        SilentRenderer(),
        defer_submission=False,
        stop=None,
        terminal_input=terminal_input,
    ).read()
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
    return b"RESULT=" + str(len(value)).encode() + b":" + digest


def test_empty_paste_submits_empty_input():
    editor, renderer = make_editor()

    assert submit_paste(editor, "") == ""
    assert renderer.submissions == [False]


def test_real_pty_empty_paste_submits_zero_bytes():
    output = run_real_paste(b"")

    assert expected_result(b"") in output


def test_zero_bytes_at_empty_prompt_is_clean_eof():
    editor, renderer = make_editor()

    with pytest.raises(EOFError):
        editor._handle_key(EOF_KEY, editor._terminal_input)

    assert renderer.cancelled


def test_pasted_nul_byte_is_ignored():
    editor, _ = make_editor()

    assert submit_paste(editor, "before\x00after") == "beforeafter"


def test_real_pty_pasted_nul_byte_is_ignored():
    output = run_real_paste(b"before\x00after")

    assert expected_result(b"beforeafter") in output


def test_half_megabyte_paste_is_not_truncated():
    editor, renderer = make_editor()
    payload = "x" * 500_000

    result = submit_paste(editor, payload)

    assert result == payload
    assert renderer.renders[-1] == (payload, len(payload))


def test_real_pty_half_megabyte_paste_is_not_truncated():
    payload = b"x" * 500_000

    output = run_real_paste(payload)

    assert expected_result(payload) in output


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
            "\n"
            if character in {"\n", "\r"}
            else character
            for character in payload
            if character in {"\n", "\r", "\t"} or character.isprintable()
        )

        assert submit_paste(editor, payload) == expected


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
        os.write(write_descriptor, remaining)
    finally:
        os.close(write_descriptor)

    try:
        assert _decode_character(read_descriptor, first_byte) == expected
    finally:
        os.close(read_descriptor)
