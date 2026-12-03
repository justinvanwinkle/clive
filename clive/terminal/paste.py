import os
import select
import time
import unicodedata

from clive.constants import BRACKETED_PASTE_END
from clive.constants import BRACKETED_PASTE_START
from clive.constants import EOF_KEY
from clive.constants import TERMINAL_ESCAPE_MAX_BYTES
from clive.constants import TERMINAL_INPUT_CHUNK_BYTES


class CapturedPaste:
    def __init__(self, data, error=None):
        self.data = data
        self.error = error


class InputWakeup(Exception):
    pass


def _is_disallowed_control(character):
    return unicodedata.category(character) == "Cc" and character not in "\t\r\n"


def inline_paste_text(data, config):
    if len(data) > config.inline_max_bytes:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if any(_is_disallowed_control(character) for character in text):
        return None
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if text.count("\n") + 1 > config.inline_max_lines:
        return None
    return text


class PasteReader:
    """Own undecoded input across prompts, including paste framing."""

    def __init__(
        self, descriptor, config, *, input_poll_seconds, escape_sequence_seconds
    ):
        self._descriptor = descriptor
        self._config = config
        self._poll_seconds = input_poll_seconds
        self._escape_seconds = escape_sequence_seconds
        self._wakeup = None
        self._pending = bytearray()
        self._typing_bytes = 0
        self._eof = False
        self._discarding = None

    def next_input(self, stop=None, *, wakeup=None):
        self._wakeup = wakeup
        self._check_stop(stop)
        if self._discarding == "burst":
            return self._discard_burst(stop)
        if self._discarding == "frame":
            return self._discard_tail(stop)
        if not self._fill(None, stop):
            return EOF_KEY
        detect_burst = self._config is not None and not self._typing_bytes
        first = self._take(1)
        if first == b"\x1b":
            sequence = self._escape(stop)
            if (
                self._config is not None
                and sequence == BRACKETED_PASTE_START[1:]
            ):
                return self._collect(b"", framed=True, stop=stop)
            return sequence
        if detect_burst and first[0] >= 32 and first != b"\x7f":
            candidate = bytearray(first)
            while len(candidate) < self._config.burst_min_bytes:
                if not self._fill(self._config.burst_gap_seconds, stop):
                    break
                if self._pending[0] == 27:
                    break
                candidate.extend(self._take(1))
            if len(candidate) >= self._config.burst_min_bytes:
                return self._collect(candidate, framed=False, stop=stop)
            self._pending[:0] = candidate
            self._typing_bytes = len(candidate)
            first = self._take(1)
        return self._character(first, stop)

    def _collect(self, initial, *, framed, stop):
        marker = BRACKETED_PASTE_END if framed else BRACKETED_PASTE_START
        data = bytearray(initial)
        size = len(data)
        deadline = time.monotonic() + self._config.receive_timeout_seconds
        while True:
            self._check_stop(stop)
            position = self._pending.find(marker)
            if position >= 0:
                part = self._take(position)
                if framed:
                    self._take(len(marker))
                size += len(part)
                if size <= self._config.max_bytes:
                    data.extend(part)
                return self._captured(data, size)
            # Keep a possible split delimiter. Everything before it is payload.
            count = max(0, len(self._pending) - len(marker) + 1)
            if count:
                part = self._take(count)
                size += len(part)
                if size <= self._config.max_bytes:
                    data.extend(part)
                else:
                    data.clear()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._discarding = "frame" if framed else "burst"
                return CapturedPaste(
                    b"", "paste timed out; discarding until a paste boundary"
                )
            timeout = remaining
            if not framed:
                timeout = min(timeout, self._config.burst_idle_seconds)
            if not self._receive(timeout, stop):
                if framed:
                    self._discarding = None if self._eof else "frame"
                    if self._eof:
                        reason = "ended before closing marker"
                    else:
                        reason = "timed out; discarding until a paste boundary"
                    return CapturedPaste(b"", f"paste {reason}")
                size += len(self._pending)
                if size <= self._config.max_bytes:
                    data.extend(self._pending)
                self._pending.clear()
                return self._captured(data, size)

    def _captured(self, data, size):
        if size > self._config.max_bytes:
            return CapturedPaste(
                b"", f"paste exceeds {self._config.max_bytes}-byte limit"
            )
        return CapturedPaste(bytes(data))

    def _discard_tail(self, stop):
        deadline = time.monotonic() + self._config.receive_timeout_seconds
        while True:
            self._check_stop(stop)
            end = self._pending.find(BRACKETED_PASTE_END)
            start = self._pending.find(BRACKETED_PASTE_START)
            positions = [position for position in (end, start) if position >= 0]
            if positions:
                position = min(positions)
                self._take(position + len(BRACKETED_PASTE_END))
                self._discarding = None
                if position == start:
                    return self._collect(b"", framed=True, stop=stop)
                return self.next_input(stop)
            keep = len(BRACKETED_PASTE_END) - 1
            if len(self._pending) > keep:
                self._take(len(self._pending) - keep)
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._receive(remaining, stop):
                if self._eof:
                    return EOF_KEY
                return CapturedPaste(
                    b"", "paste recovery is waiting for a paste boundary"
                )

    def _discard_burst(self, stop):
        deadline = time.monotonic() + self._config.receive_timeout_seconds
        self._pending.clear()
        while self._receive(self._config.burst_idle_seconds, stop):
            self._pending.clear()
            if time.monotonic() >= deadline:
                return CapturedPaste(
                    b"", "paste recovery is waiting for an input idle gap"
                )
        self._discarding = None
        return CapturedPaste(b"")

    def _character(self, first, stop):
        if first[0] < 128:
            return first.decode("utf-8")
        if 0xC2 <= first[0] <= 0xDF:
            length = 2
        elif 0xE0 <= first[0] <= 0xEF:
            length = 3
        elif 0xF0 <= first[0] <= 0xF4:
            length = 4
        else:
            return "\ufffd"
        data = bytearray(first)
        while len(data) < length:
            if not self._fill(self._escape_seconds, stop):
                break
            if not 0x80 <= self._pending[0] <= 0xBF:
                break
            data.extend(self._take(1))
        return data.decode("utf-8", errors="replace")

    def _escape(self, stop):
        sequence = bytearray()
        while self._fill(self._escape_seconds, stop):
            sequence.extend(self._take(1))
            if sequence in (b"[", b"O"):
                continue
            if sequence.startswith((b"[", b"O")):
                if 0x40 <= sequence[-1] <= 0x7E:
                    break
            else:
                break
            if len(sequence) >= TERMINAL_ESCAPE_MAX_BYTES:
                break
        return bytes(sequence)

    def _take(self, size):
        data = bytes(self._pending[:size])
        del self._pending[:size]
        self._typing_bytes = max(0, self._typing_bytes - size)
        return data

    def _fill(self, timeout_seconds, stop):
        self._check_stop(stop)
        return bool(self._pending) or self._receive(timeout_seconds, stop)

    def _receive(self, timeout_seconds, stop):
        if self._eof:
            return False
        if timeout_seconds is None:
            deadline = None
        else:
            deadline = time.monotonic() + timeout_seconds
        while True:
            self._check_stop(stop)
            if (
                timeout_seconds is None
                and self._wakeup is not None
                and self._wakeup()
            ):
                raise InputWakeup
            if deadline is None:
                remaining = self._poll_seconds
            else:
                remaining = max(0, deadline - time.monotonic())
            readable, _, _ = select.select(
                [self._descriptor], [], [], min(remaining, self._poll_seconds)
            )
            if readable:
                data = os.read(self._descriptor, TERMINAL_INPUT_CHUNK_BYTES)
                self._pending.extend(data)
                self._eof = not data
                return bool(data)
            if deadline is not None and time.monotonic() >= deadline:
                return False

    def _check_stop(self, stop):
        if stop is not None and stop.is_set():
            message = "terminal input stopped"
            raise InterruptedError(message)
