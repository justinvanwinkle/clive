import os
import termios
from contextlib import contextmanager

from clive.constants import TERMIOS_OUTPUT_FLAGS_INDEX


class PlainSessionOutput:
    """Borrow one destination without terminal editing or wait animation."""

    supports_waiting = False
    supports_replace_output = False

    def __init__(self, stream):
        self._stream = stream

    def write(self, text):
        return self._stream.write(text)

    def flush(self):
        self._stream.flush()

    def fileno(self):
        return self._stream.fileno()

    def isatty(self):
        return self._stream.isatty()

    def begin_waiting(self, speed):
        pass

    def end_waiting(self):
        pass

    def replace_output(self, previous, current):
        pass

    def write_command_output(self, data):
        if not write_command_bytes(self._stream, data):
            message = "output stream has no byte channel"
            raise OSError(message)
        return len(data)


def write_command_bytes(stream, data):
    """Write opaque bytes through a stream's byte channel, if available."""
    try:
        write_output = stream.write_command_output
    except AttributeError:
        write_output = None
    if callable(write_output):
        write_output(data)
        return True
    stream.flush()
    try:
        binary = stream.buffer
    except AttributeError:
        binary = None
    with processed_terminal_newlines(stream):
        if binary is not None:
            remaining = memoryview(data)
            while remaining:
                written = binary.write(remaining)
                if written is None or written <= 0:
                    message = "command output byte write made no progress"
                    raise OSError(message)
                remaining = remaining[written:]
            binary.flush()
            return True
        try:
            descriptor = stream.fileno()
        except AttributeError, OSError, ValueError:
            return False
        write_descriptor_bytes(descriptor, data)
        return True


def write_descriptor_bytes(descriptor, data):
    remaining = memoryview(data)
    while remaining:
        written = os.write(descriptor, remaining)
        if written == 0:
            message = "command output byte write made no progress"
            raise OSError(message)
        remaining = remaining[written:]


@contextmanager
def processed_terminal_newlines(stream):
    try:
        descriptor = stream.fileno()
        previous_settings = termios.tcgetattr(descriptor)
    except AttributeError, OSError, ValueError, termios.error:
        yield
        return
    output_flags = previous_settings[TERMIOS_OUTPUT_FLAGS_INDEX]
    required_flags = termios.OPOST | termios.ONLCR
    if output_flags & required_flags == required_flags:
        yield
        return
    processed_settings = list(previous_settings)
    processed_settings[TERMIOS_OUTPUT_FLAGS_INDEX] |= required_flags
    termios.tcsetattr(descriptor, termios.TCSANOW, processed_settings)
    try:
        yield
    finally:
        termios.tcsetattr(descriptor, termios.TCSANOW, previous_settings)
