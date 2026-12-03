import subprocess
import sys

import pytest

from clive.clipboard import Clipboard


class ClipboardCommands:
    def __init__(self, formats=None):
        self.formats = (
            {"text/plain": b"hello\n"} if formats is None else formats
        )
        self.timeout = None

    def run(self, command, *, input, stdout, stderr, timeout, env, check):
        assert stdout == subprocess.PIPE
        assert stderr == subprocess.PIPE
        assert not check
        assert isinstance(env, dict)
        self.timeout = timeout
        data = b""
        if command[0] == "wl-paste":
            if "--list-types" in command:
                data = "\n".join(self.formats).encode()
            else:
                assert "--no-newline" in command
                data = self.formats[command[-1]]
        elif command[0] == "wl-copy":
            self.formats = {command[-1]: input}
        elif command[0] == "xclip":
            if "-i" in command:
                self.formats = {command[-1]: input}
            elif command[-1] == "TARGETS":
                data = "\n".join(self.formats).encode()
            else:
                data = self.formats[command[-1]]
        elif command[0] == "pbpaste":
            data = self.formats["text/plain"]
        elif command[0] == "osascript":
            if "board.clearContents" in command[-1]:
                self.formats = {"text/plain": input}
            else:
                data = self.native_packet()
        elif command[0] == "powershell.exe":
            if "Set-Clipboard" in command[-1]:
                self.formats = {"text/plain": input}
            else:
                data = self.native_packet()
        else:
            raise AssertionError(command)
        return subprocess.CompletedProcess(command, 0, data, b"")

    def native_packet(self):
        if "text/plain" in self.formats:
            return b"T" + self.formats["text/plain"]
        if "image/png" in self.formats:
            return b"P" + self.formats["image/png"]
        return b""


def clipboard(fake, backend="wayland", **kwargs):
    environments = {
        "wayland": {"WAYLAND_DISPLAY": "wayland-0"},
        "x11": {"DISPLAY": ":0"},
        "wsl": {"WSL_DISTRO_NAME": "Ubuntu"},
        "macos": {},
    }
    return Clipboard(
        2,
        max_bytes=1024,
        runner=fake.run,
        system="Darwin" if backend == "macos" else "Linux",
        environment=environments[backend],
        which=lambda command: command,
        **kwargs,
    )


@pytest.mark.parametrize("backend", ["wayland", "x11", "macos", "wsl"])
@pytest.mark.parametrize(
    "payload", [b"", b"hello\n", "emoji \U0001f680".encode()]
)
def test_copy_then_read_preserves_text(backend, payload):
    fake = ClipboardCommands()
    service = clipboard(fake, backend)
    assert service.copy(payload) == backend
    assert service.read()[0] == payload
    assert fake.timeout == 2


@pytest.mark.parametrize("backend", ["wayland", "x11"])
def test_binary_clipboard_round_trip(backend):
    fake = ClipboardCommands()
    service = clipboard(fake, backend)
    data = b"\x89PNG\x00\xff\x1b[31m"
    service.copy(data, "image/png")
    assert service.read() == (data, "image/png")


def test_plain_text_preferred_over_rich_alternative():
    fake = ClipboardCommands({"text/html": b"<b>x</b>", "text/plain": b"x"})
    assert clipboard(fake).read() == (b"x", "text/plain")


def test_unknown_binary_mime_is_preserved():
    fake = ClipboardCommands({"application/octet-stream": b"\x00\xff"})
    assert clipboard(fake).read() == (b"\x00\xff", "application/octet-stream")


def test_x11_utf8_target_is_reported_as_text():
    fake = ClipboardCommands({"UTF8_STRING": b"hello"})
    assert clipboard(fake, "x11").read() == (
        b"hello",
        "text/plain;charset=utf-8",
    )


def test_missing_representations_is_not_empty_text():
    with pytest.raises(RuntimeError, match="no supported representation"):
        clipboard(ClipboardCommands({})).read()


@pytest.mark.parametrize("backend", ["macos", "wsl"])
def test_unsupported_binary_copy_leaves_clipboard_unchanged(backend):
    fake = ClipboardCommands()
    with pytest.raises(RuntimeError, match="plain text only"):
        clipboard(fake, backend).copy(b"binary", "image/png")
    assert fake.formats == {"text/plain": b"hello\n"}


def test_no_display_reports_unavailable():
    with pytest.raises(RuntimeError, match="no accessible system clipboard"):
        Clipboard(1, max_bytes=1024, system="Linux", environment={}).read()


def test_missing_utility_reports_its_name():
    service = Clipboard(
        1,
        max_bytes=1024,
        system="Darwin",
        environment={},
        which=lambda _command: None,
    )
    with pytest.raises(RuntimeError, match="osascript"):
        service.read()


def test_timeout_is_explicit():
    class SlowCommands:
        def run(self, command, **kwargs):
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    with pytest.raises(TimeoutError, match="clipboard command timed out"):
        clipboard(SlowCommands()).read()


def test_failure_does_not_echo_clipboard_diagnostics():
    class FailedCommands:
        def run(self, command, **_kwargs):
            return subprocess.CompletedProcess(command, 1, b"", b"secret")

    with pytest.raises(RuntimeError, match="exit 1") as failure:
        clipboard(FailedCommands()).read()
    assert "secret" not in str(failure.value)


def test_requires_positive_timeout():
    with pytest.raises(ValueError, match="positive"):
        Clipboard(0, max_bytes=1024)


def test_subprocess_pipe_preserves_binary_bytes():
    data = b"\x00\xff\x1b[31m\r\n"
    service = Clipboard(2, max_bytes=1024)
    command = [
        sys.executable,
        "-c",
        "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())",
    ]
    assert service._run(command, data) == data


@pytest.mark.parametrize("backend", ["macos", "wsl"])
def test_native_screenshot_read_preserves_image_bytes(backend):
    data = b"\x89PNG\x00\xff"
    service = clipboard(ClipboardCommands({"image/png": data}), backend)
    assert service.read() == (data, "image/png")


def test_subprocess_read_rejects_oversize_without_truncation():
    service = Clipboard(2, max_bytes=16)
    command = [sys.executable, "-c", "print('x' * 100000)"]
    with pytest.raises(ValueError, match="exceeds 16 bytes"):
        service._run(command)


def test_subprocess_read_accepts_exact_limit():
    service = Clipboard(2, max_bytes=16)
    command = [sys.executable, "-c", "import os; os.write(1, b'x' * 16)"]
    assert service._run(command) == b"x" * 16


@pytest.mark.parametrize("backend", ["macos", "wsl"])
def test_native_read_allows_tag_in_addition_to_payload_limit(backend):
    data = b"x" * 1024
    fake = ClipboardCommands({"text/plain": data})
    assert clipboard(fake, backend).read()[0] == data


@pytest.mark.parametrize("backend", ["macos", "wsl"])
def test_native_read_prefers_text_over_image(backend):
    fake = ClipboardCommands({"text/plain": b"text", "image/png": b"image"})
    assert clipboard(fake, backend).read()[0] == b"text"


@pytest.mark.parametrize("backend", ["macos", "wsl"])
def test_native_empty_clipboard_is_distinct_from_empty_text(backend):
    with pytest.raises(RuntimeError, match="no supported representation"):
        clipboard(ClipboardCommands({}), backend).read()


def test_copy_rejects_oversize_before_replacing_clipboard():
    fake = ClipboardCommands()
    service = clipboard(fake)
    with pytest.raises(ValueError, match="exceeds"):
        service.copy(b"x" * 1025)
    assert fake.formats == {"text/plain": b"hello\n"}


def test_subprocess_timeout_is_bounded():
    service = Clipboard(0.1, max_bytes=1024)
    command = [sys.executable, "-c", "import time; time.sleep(60)"]
    with pytest.raises(TimeoutError, match="timed out"):
        service._run(command)


@pytest.mark.parametrize("data", [b"\x00", b"\xff"])
def test_macos_invalid_text_does_not_replace_clipboard(data):
    fake = ClipboardCommands()
    with pytest.raises(ValueError):
        clipboard(fake, "macos").copy(data)
    assert fake.formats == {"text/plain": b"hello\n"}
