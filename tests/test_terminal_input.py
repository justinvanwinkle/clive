import os
import pty
import select
import subprocess
import sys
import time

import pytest


@pytest.mark.parametrize(
    "keys", [b"\x1b[200~first\nsecond\x1b[201~\r", b"first\x1b[13;2usecond\r"]
)
def test_multiline_input_remains_one_editable_buffer(keys):
    return_code, output = _run_editor(keys)

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='first\\nsecond'" in output
    assert b"\x1b[?1049h" not in output


def test_plain_return_uses_inline_curses_editor():
    return_code, output = _run_editor(b"single line\r")

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='single line'" in output
    assert b"\x1b[?1049h" not in output
    accepted_input = output.rfind(b"> single line")
    editing_ended = output.index(b"\x1b[?2004l\x1b[<u")
    ordinary_output = output.index(b"RESULT='single line'")
    assert accepted_input < editing_ended < ordinary_output


def test_csi_u_control_sequence_is_handled_instead_of_inserted():
    return_code, output = _run_editor(b"abc\x1b[97;5uX\r")

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='Xabc'" in output
    assert b"97;5u" not in output


@pytest.mark.parametrize("newline", [b"\n", b"\x1b\r"])
def test_legacy_terminal_newline_fallbacks(newline):
    return_code, output = _run_editor(b"first" + newline + b"second\r")

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='first\\nsecond'" in output


def _run_editor(keys):
    program = (
        "from clive.input import read_input\n"
        "value = read_input('> ')\n"
        "print(f'RESULT={value!r}')\n"
    )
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
        output = _read_until(master, b"> ")
        os.write(master, keys)
        return_code = process.wait(timeout=5)
        output += _read_remaining(master)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        os.close(master)
    return return_code, output


def _read_until(descriptor, expected):
    output = b""
    deadline = time.monotonic() + 5
    while expected not in output:
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            raise TimeoutError(output)
        readable, _, _ = select.select([descriptor], [], [], timeout)
        if not readable:
            raise TimeoutError(output)
        output += os.read(descriptor, 4096)
    return output


def _read_remaining(descriptor):
    output = b""
    while True:
        try:
            output += os.read(descriptor, 4096)
        except OSError as error:
            if error.errno == 5:
                return output
            raise
