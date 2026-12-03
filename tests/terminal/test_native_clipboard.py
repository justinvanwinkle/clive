import hashlib
import os
import shutil
import subprocess

import pytest

from clive.clipboard import Clipboard
from tests.terminal.test_input import PtyProcess


@pytest.fixture
def native_wayland(request):
    if os.environ.get("CLIVE_TEST_NATIVE_CLIPBOARD") != "1":
        pytest.skip("opt in with CLIVE_TEST_NATIVE_CLIPBOARD=1")
    if hasattr(request.config, "workerinput"):
        pytest.fail("native clipboard tests require pytest -n 0")
    if not os.environ.get("WAYLAND_DISPLAY"):
        pytest.skip("a live Wayland desktop is required")
    if not all(shutil.which(name) for name in ("wl-paste", "wl-copy")):
        pytest.skip("wl-clipboard is required")
    return Clipboard(5, max_bytes=64 * 1024 * 1024)


def native_read(mime):
    result = subprocess.run(
        ["wl-paste", "--no-newline", "--type", mime],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=5,
        check=True,
    )
    return result.stdout


def test_native_wayland_read_matches_independent_utility(native_wayland):
    data, mime = native_wayland.read()
    expected = native_read(mime)
    assert (
        hashlib.sha256(data).hexdigest() == hashlib.sha256(expected).hexdigest()
    )


def test_ctrl_v_in_real_clive_reads_native_clipboard(native_wayland, tmp_path):
    expected, _mime = native_wayland.read()
    config = tmp_path / "clive.toml"
    config.write_text(
        'session_root = "sessions"\n[tools]\nenabled = false\n',
        encoding="utf-8",
    )
    program = f"""
import sys
from clive.app import main
sys.argv = ['clive', '-q', '--config', {str(config)!r}]
main()
"""
    terminal = PtyProcess(program)
    try:
        terminal.read_until(b"\x1b[?2004h")
        terminal.write(b"\x16")
        terminal.read_until(b"[pasted ")
        assert b"Command output" not in terminal.output
        terminal.write(b"\x15/exit\r")
        assert terminal.wait() == 0
        files = list((tmp_path / "sessions").glob("*/command_outputs/[!.]*"))
        assert len(files) == 1
        actual_digest = hashlib.sha256(files[0].read_bytes()).hexdigest()
        assert actual_digest == hashlib.sha256(expected).hexdigest()
        assert len(terminal.output) < 20000
    finally:
        terminal.close()
        # Do not retain the user's clipboard in pytest's temporary history.
        for path in (tmp_path / "sessions").glob("*/command_outputs/*"):
            path.unlink()


def test_native_wayland_copy_roundtrip_restores_clipboard(native_wayland):
    if os.environ.get("CLIVE_TEST_CLIPBOARD_WRITE") != "1":
        pytest.skip("writes require CLIVE_TEST_CLIPBOARD_WRITE=1")
    formats = (
        subprocess
        .run(
            ["wl-paste", "--list-types"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=True,
        )
        .stdout.decode()
        .splitlines()
    )
    if len(formats) != 1:
        pytest.skip("cannot losslessly restore a multi-format clipboard")
    mime = formats[0]
    original = native_read(mime)
    try:
        for payload, selected in (
            ("Clive native round trip 🚀\n".encode(), "text/plain"),
            (b"\x00\xff\x1b[31m\r\n", "application/octet-stream"),
        ):
            native_wayland.copy(payload, selected)
            matches = native_read(selected) == payload
            assert matches, "native copy changed the payload"
            matches = native_wayland.read()[0] == payload
            assert matches, "native read changed the payload"
    finally:
        subprocess.run(
            ["wl-copy", "--type", mime],
            input=original,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=True,
        )
        restored = native_read(mime)
        assert (
            hashlib.sha256(restored).hexdigest()
            == hashlib.sha256(original).hexdigest()
        )
