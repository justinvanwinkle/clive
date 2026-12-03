import codecs
import re

_TOKEN = re.compile(r"\x1b|\x9b|[^\x1b\x9b\x00-\x1f\x7f]+|[\r\n\t\b]")
_CSI_END = re.compile(r"[@-~]")
_STRING_END = re.compile(r"\x1b\\")
_OSC_END = re.compile(r"\x07|\x1b\\")


class TerminalSequences:
    def __init__(self):
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._pending = ""

    def feed(self, data):
        text = data if isinstance(data, str) else self._decoder.decode(data)
        text = self._pending + text
        self._pending = ""
        offset = 0
        while match := _TOKEN.search(text, offset):
            token = match.group()
            offset = match.end()
            if token not in ("\x1b", "\x9b"):
                yield token, False
                continue
            end = _sequence_end(text, match.start())
            if end is None:
                self._pending = text[match.start() :]
                return
            sequence = text[match.start() : end]
            if token == "\x9b":
                sequence = "\x1b[" + sequence[1:]
            yield sequence, True
            offset = end

    def discard_partial(self):
        self._pending = ""


def _sequence_end(text, start):
    after = start + 1
    if text[start] == "\x9b":
        terminator = _CSI_END
    else:
        if after == len(text):
            return None
        kind = text[after]
        after += 1
        if kind == "[":
            terminator = _CSI_END
        elif kind == "]":
            terminator = _OSC_END
        elif kind in "PX^_":
            terminator = _STRING_END
        elif kind in "()":
            return after + 1 if after < len(text) else None
        else:
            return after
    match = terminator.search(text, after)
    return None if match is None else match.end()
