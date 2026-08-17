import json
import sys
from pathlib import Path

from clive.modes.rust import RustMode

FAKE_SERVER = Path(__file__).parent / "fake_lsp_server.py"


def make_mode(tmp_path):
    journal_path = tmp_path / "journal.jsonl"
    command = [sys.executable, str(FAKE_SERVER), str(journal_path), "push", "1"]
    mode = RustMode(
        tmp_path,
        command,
        analyzer_version="test",
        install_timeout_seconds=1,
        request_timeout_seconds=1,
    )
    return mode, journal_path


def test_rust_mode_opens_rs_file_and_uses_push_diagnostics(tmp_path):
    path = tmp_path / "main.rs"
    path.write_text("fn main() {}\n")
    mode, journal_path = make_mode(tmp_path)

    with mode:
        diagnostics = mode.diagnostics(path)

    journal = [
        json.loads(line) for line in journal_path.read_text().splitlines()
    ]
    did_open = next(
        item for item in journal if item.get("method") == "textDocument/didOpen"
    )
    assert did_open["params"]["textDocument"]["languageId"] == "rust"
    assert diagnostics[0]["path"] == "main.rs"
    assert not any(
        item.get("method") == "textDocument/diagnostic" for item in journal
    )


def test_rust_mode_ignores_unsupported_files(tmp_path):
    path = tmp_path / "main.c"
    path.write_text("int main(void) {}\n")
    mode, journal_path = make_mode(tmp_path)

    with mode:
        diagnostics = mode.diagnostics(path)

    assert diagnostics is None
    assert not journal_path.exists()
