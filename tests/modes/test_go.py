from clive.modes.go import GoMode
from clive.providers.http import Cancellation
from clive.worker_thread import Shutdown
from tests.modes.fake_lsp_server import fake_lsp_command
from tests.modes.fake_lsp_server import read_journal


def make_mode(tmp_path):
    journal_path = tmp_path / "journal.jsonl"
    mode = GoMode(
        tmp_path,
        fake_lsp_command(journal_path, "push"),
        shutdown=Shutdown(),
        reader_shutdown_timeout_seconds=1,
        go_version="test",
        gopls_version="test",
        install_timeout_seconds=1,
        request_timeout_seconds=1,
        build_progress_seconds=5,
        termination_timeout_seconds=5,
        lock_poll_seconds=0.01,
    )
    return mode, journal_path


def test_go_mode_opens_go_file_and_uses_push_diagnostics(tmp_path):
    path = tmp_path / "main.go"
    path.write_text("package main\n")
    mode, journal_path = make_mode(tmp_path)

    with mode:
        diagnostics = mode.diagnostics(path, cancel=Cancellation())

    journal = read_journal(journal_path)
    did_open = next(
        item for item in journal if item.get("method") == "textDocument/didOpen"
    )
    assert did_open["params"]["textDocument"]["languageId"] == "go"
    assert diagnostics[0]["path"] == "main.go"
    assert not any(
        item.get("method") == "textDocument/diagnostic" for item in journal
    )


def test_go_mode_ignores_unsupported_files(tmp_path):
    path = tmp_path / "main.c"
    path.write_text("int main(void) {}\n")
    mode, journal_path = make_mode(tmp_path)

    with mode:
        diagnostics = mode.diagnostics(path, cancel=Cancellation())

    assert diagnostics is None
    assert not journal_path.exists()
