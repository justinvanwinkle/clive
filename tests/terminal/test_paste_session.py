import stat

import pytest

from tests.terminal.test_input import PtyProcess


@pytest.mark.parametrize("framed", [False, True])
def test_real_session_records_paste_without_echo_or_provider_request(
    tmp_path, framed
):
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
    payload = b"PRIVATE-PASTE-CONTENT\r\n" * 400
    wire = b"\x1b[200~" + payload + b"\x1b[201~" if framed else payload
    try:
        terminal.read_until(b"\x1b[?2004h")
        terminal.write(wire)
        terminal.read_until(b"[pasted ")
        assert b"Command output" not in terminal.output
        assert b"PRIVATE-PASTE-CONTENT" not in terminal.output
        terminal.write(b"\x15/exit\r")
        assert terminal.wait() == 0
        assert b"PRIVATE-PASTE-CONTENT" not in terminal.output
    finally:
        terminal.close()
    sessions = list((tmp_path / "sessions").iterdir())
    assert len(sessions) == 1
    files = list((sessions[0] / "command_outputs").glob("*.txt"))
    assert len(files) == 1
    assert files[0].read_bytes() == payload
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    transcript = (sessions[0] / "prefix.log").read_text(encoding="utf-8")
    assert "PRIVATE-PASTE-CONTENT" not in transcript
    assert files[0].name not in transcript
    assert (sessions[0] / "conversation.jsonl").read_bytes() == b""
