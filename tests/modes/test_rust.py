import json
import sys
from pathlib import Path

from clive.modes.rust import RustMode

FAKE_SERVER = Path(__file__).parent / "fake_lsp_server.py"


def make_mode(tmp_path):
    journal_path = tmp_path / "journal.jsonl"
    command = [
        sys.executable,
        str(FAKE_SERVER),
        str(journal_path),
        "status_pull",
        "1",
    ]
    mode = RustMode(
        tmp_path,
        command,
        analyzer_version="test",
        install_timeout_seconds=1,
        request_timeout_seconds=1,
    )
    return mode, journal_path


def test_rust_mode_opens_detached_rs_file_and_pulls_after_server_is_ready(
    tmp_path,
):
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
    initialize = next(
        item for item in journal if item.get("method") == "initialize"
    )
    assert did_open["params"]["textDocument"]["languageId"] == "rust"
    assert initialize["params"]["initializationOptions"] == {
        "linkedProjects": [str(path)],
        "checkOnSave": False,
    }
    assert diagnostics[0]["path"] == "main.rs"
    assert any(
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
