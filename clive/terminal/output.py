"""Compatibility filtering for terminal output."""

from contextlib import contextmanager
from contextlib import redirect_stdout

_URXVT_UNSUPPORTED_SEQUENCES = frozenset((
    b"\x1b[?2026h",
    b"\x1b[?2026l",
    b"\x1b[>1u",
    b"\x1b[<u",
))


class UrxvtOutputFilter:
    """Reduce Clive's output to capabilities provided by stock URxvt."""

    def __init__(self):
        self._pending = b""

    def feed(self, value):
        data = self._pending + value
        self._pending = b""
        output = bytearray()
        offset = 0
        while offset < len(data):
            escape = data.find(b"\x1b[", offset)
            if escape < 0:
                output.extend(data[offset:])
                break
            output.extend(data[offset:escape])
            end = _csi_end(data, escape + 2)
            if end is None:
                self._pending = data[escape:]
                break
            output.extend(_filter_csi(data[escape:end]))
            offset = end
        return bytes(output)

    def finish(self):
        pending = self._pending
        self._pending = b""
        return pending


class FilteredTerminalOutput:
    """A text stream applying a byte-level terminal output filter."""

    def __init__(self, stream, output_filter):
        self._stream = stream
        self.terminal_output_filter = output_filter

    def write(self, text):
        data = self.terminal_output_filter.feed(text.encode())
        self._stream.write(data.decode())
        return len(text)

    def flush(self):
        self._stream.flush()

    def fileno(self):
        return self._stream.fileno()

    def isatty(self):
        return self._stream.isatty()

    @property
    def encoding(self):
        return self._stream.encoding

    def finish(self):
        pending = self.terminal_output_filter.finish()
        if pending:
            self._stream.write(pending.decode())
        self._stream.flush()


@contextmanager
def filtered_terminal_output(stream, output_filter):
    filtered = FilteredTerminalOutput(stream, output_filter)
    try:
        with redirect_stdout(filtered):
            yield
    finally:
        filtered.finish()


def _csi_end(data, start):
    for index in range(start, len(data)):
        if 0x40 <= data[index] <= 0x7E:
            return index + 1
    return None


def _filter_csi(sequence):
    if sequence in _URXVT_UNSUPPORTED_SEQUENCES:
        return b""
    if not sequence.endswith(b"m"):
        return sequence
    try:
        values = [
            int(value) if value else 0 for value in sequence[2:-1].split(b";")
        ]
    except ValueError:
        return sequence
    filtered = []
    index = 0
    while index < len(values):
        value = values[index]
        if (
            value in {38, 48}
            and values[index + 1 : index + 2] == [2]
            and len(values) >= index + 5
            and all(
                0 <= channel <= 255 for channel in values[index + 2 : index + 5]
            )
        ):
            filtered.extend((
                value,
                5,
                _rgb_to_256(*values[index + 2 : index + 5]),
            ))
            index += 5
            continue
        filtered.append(value)
        index += 1
    parameters = b";".join(str(value).encode() for value in filtered)
    return b"\x1b[" + parameters + b"m"


def _rgb_to_256(red, green, blue):
    levels = (0, 95, 135, 175, 215, 255)
    indexes = tuple(
        min(range(len(levels)), key=lambda index: abs(channel - levels[index]))
        for channel in (red, green, blue)
    )
    cube = tuple(levels[index] for index in indexes)
    cube_distance = sum(
        (channel - candidate) ** 2
        for channel, candidate in zip((red, green, blue), cube, strict=True)
    )
    average = (red + green + blue) / 3
    grey_index = min(
        range(24), key=lambda index: abs(average - (8 + index * 10))
    )
    grey = 8 + grey_index * 10
    grey_distance = sum((channel - grey) ** 2 for channel in (red, green, blue))
    if grey_distance < cube_distance:
        return 232 + grey_index
    return 16 + 36 * indexes[0] + 6 * indexes[1] + indexes[2]
