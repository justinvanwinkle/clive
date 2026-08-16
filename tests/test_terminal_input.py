import os
import pty
import select
import subprocess
import sys
import time
from contextlib import suppress

import pytest

ENTRY_BACKGROUND = b"\x1b[48;2;24;24;24m"
ERASE_TO_LINE_END = b"\x1b[K"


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
    editing_ended = output.index(b"\x1b[?2004l\x1b[<u")
    accepted_input = output.rfind(b"single line", 0, editing_ended)
    ordinary_output = output.index(b"RESULT='single line'")
    assert accepted_input < editing_ended < ordinary_output


def test_multiline_area_reapplies_background_after_newline():
    return_code, output = _run_editor(b"first\nsecond\r")

    assert return_code == 0, output.decode(errors="replace")
    colored_rows = (
        ENTRY_BACKGROUND
        + ERASE_TO_LINE_END
        + ENTRY_BACKGROUND
        + b"first\x1b[0m\r\n"
        + ENTRY_BACKGROUND
        + ERASE_TO_LINE_END
        + ENTRY_BACKGROUND
        + b"second\x1b[0m"
    )
    assert colored_rows in output


def test_repaint_hides_cursor_until_it_reaches_the_input_position():
    return_code, output = _run_editor(b"text\r")

    assert return_code == 0, output.decode(errors="replace")
    assert b"\x1b[?25l" in output
    assert b"\x1b[?25h" in output


def test_control_c_clears_input_without_leaving_editor():
    return_code, output = _run_editor(b"discard\x03kept\r")

    assert return_code == 0, output.decode(errors="replace")
    assert b"RESULT='kept'" in output
    assert b"KeyboardInterrupt" not in output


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


def test_renderer_output_erases_and_redraws_active_editor():
    return_code, output = _run_editor_with_output(b"draft")

    assert return_code == 0, output.decode(errors="replace")
    output_start = output.index(b"FIRST\nSECOND\n")
    after_output = output[output_start:]
    redraw = ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"draft"
    assert redraw in after_output
    assert after_output.index(b"FIRST") < after_output.index(b"SECOND")
    assert b"RESULT='draft done'" in output


def test_renderer_flush_does_not_redraw_stale_editor_text():
    return_code, output = _run_editor_with_output(b"current")

    assert return_code == 0, output.decode(errors="replace")
    after_output = output[output.index(b"FIRST\nSECOND\n") :]
    final_redraw = (
        ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"current"
    )
    assert final_redraw in after_output
    stale_redraw = (
        ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"curr\x1b[0m"
    )
    assert stale_redraw not in after_output


def test_session_accepts_queued_input_while_response_streams():
    read_descriptor, write_descriptor = os.pipe()
    program = _streaming_session_program(read_descriptor)
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-c", program],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
        pass_fds=(read_descriptor,),
    )
    os.close(slave)
    os.close(read_descriptor)
    colored_second_input = (
        ENTRY_BACKGROUND + ERASE_TO_LINE_END + ENTRY_BACKGROUND + b"two"
    )
    try:
        output = _read_until(master, ENTRY_BACKGROUND)
        os.write(master, b"one\r")
        output += _read_until(master, b"FIRST")
        os.write(master, b"two\r")
        output += _read_until(master, colored_second_input)
        os.write(write_descriptor, b"1")
        os.close(write_descriptor)
        output += _read_until(master, b"THIRD")
        os.write(master, b"exit\r")
        return_code = process.wait(timeout=5)
        output += _read_remaining(master)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        with suppress(OSError):
            os.close(write_descriptor)
        os.close(master)

    assert return_code == 0, output.decode(errors="replace")
    assert b"REQUESTS=2" in output
    second_response = output.index(b"SECOND")
    committed_second_input = output.index(colored_second_input, second_response)
    third_response = output.index(b"THIRD", committed_second_input)
    assert second_response < committed_second_input < third_response


def _run_editor(keys):
    program = (
        "from clive.input import read_input\n"
        'value = read_input("\\x01\\x1b[48;2;24;24;24m\\x02")\n'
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
        output = _read_until(master, ENTRY_BACKGROUND)
        os.write(master, keys)
        return_code = process.wait(timeout=5)
        output += _read_remaining(master)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        os.close(master)
    return return_code, output


def _streaming_session_program(release_descriptor):
    return f"""
import io
import tempfile
from pathlib import Path

from clive.shell import _run_session


class Auth:
    is_authenticated = True


class Model:
    auth = Auth()

    def __init__(self):
        self.inputs = []

    def stream_response(self, input_items):
        self.inputs.append(input_items)
        number = len(self.inputs)

        def stream():
            if number == 1:
                yield "<response>FIRST"
                import os
                os.read({release_descriptor}, 1)
                yield " SECOND</response>"
                text = "<response>FIRST SECOND</response>"
            else:
                yield "<response>THIRD</response>"
                text = "<response>THIRD</response>"
            return {{
                "output": [{{
                    "type": "message",
                    "role": "assistant",
                    "phase": "final",
                    "content": [{{"type": "output_text", "text": text}}],
                }}],
                "usage": None,
            }}

        return stream()


with tempfile.TemporaryDirectory() as directory:
    session_directory = Path(directory)
    model = Model()
    with (session_directory / "prefix.log").open("w+b") as prefix_log:
        _run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            io.StringIO(),
            model,
            session_directory,
            "test",
            "test",
            quiet=True,
            color=True,
            verbosity=0,
        )
    print(f"REQUESTS={{len(model.inputs)}}")
"""


def _run_editor_with_output(initial_text):
    read_descriptor, write_descriptor = os.pipe()
    program = (
        "import os, sys, threading\n"
        "from clive.input import TerminalRenderer, read_input\n"
        "renderer = TerminalRenderer()\n"
        "def write_output():\n"
        "    os.read(int(sys.argv[1]), 1)\n"
        "    renderer.write('FIRST\\n')\n"
        "    renderer.write('SECOND\\n')\n"
        "    renderer.flush()\n"
        "writer = threading.Thread(target=write_output)\n"
        "writer.start()\n"
        "prompt = '\\x01\\x1b[48;2;24;24;24m\\x02'\n"
        "value = read_input(prompt, renderer=renderer)\n"
        "writer.join()\n"
        "renderer.close()\n"
        "print(f'RESULT={value!r}')\n"
    )
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-c", program, str(read_descriptor)],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
        pass_fds=(read_descriptor,),
    )
    os.close(slave)
    os.close(read_descriptor)
    try:
        output = _read_until(master, ENTRY_BACKGROUND)
        os.write(master, initial_text)
        output += _read_until(master, initial_text)
        os.write(write_descriptor, b"1")
        os.close(write_descriptor)
        output += _read_until(
            master,
            ENTRY_BACKGROUND
            + ERASE_TO_LINE_END
            + ENTRY_BACKGROUND
            + initial_text,
        )
        os.write(master, b" done\r")
        return_code = process.wait(timeout=5)
        output += _read_remaining(master)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        with suppress(OSError):
            os.close(write_descriptor)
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
