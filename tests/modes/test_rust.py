from clive.modes.rust import RustMode
from clive.providers.http import Cancellation
from clive.worker_thread import Shutdown
from tests.modes.fake_lsp_server import fake_lsp_command
from tests.modes.fake_lsp_server import read_journal


def make_mode(tmp_path, server_mode="status_pull"):
    journal_path = tmp_path / "journal.jsonl"
    mode = RustMode(
        tmp_path,
        fake_lsp_command(journal_path, server_mode),
        shutdown=Shutdown(),
        reader_shutdown_timeout_seconds=1,
        analyzer_version="test",
        install_timeout_seconds=1,
        request_timeout_seconds=1,
        lock_poll_seconds=0.01,
    )
    return mode, journal_path


def test_rust_mode_opens_detached_rs_file_and_pulls_after_server_is_ready(
    tmp_path,
):
    path = tmp_path / "main.rs"
    path.write_text("fn main() {}\n")
    mode, journal_path = make_mode(tmp_path)

    with mode:
        diagnostics = mode.diagnostics(path, cancel=Cancellation())

    journal = read_journal(journal_path)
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
        diagnostics = mode.diagnostics(path, cancel=Cancellation())

    assert diagnostics is None
    assert not journal_path.exists()


def test_rust_mode_uses_pushed_diagnostics_in_cargo_project(tmp_path):
    (tmp_path / "Cargo.toml").write_text('[package]\nname = "fixture"\n')
    path = tmp_path / "main.rs"
    path.write_text("fn main() {}\n")
    mode, journal_path = make_mode(tmp_path, "status_push")

    with mode:
        diagnostics = mode.diagnostics(path, cancel=Cancellation())

    journal = read_journal(journal_path)
    initialize = next(
        item for item in journal if item.get("method") == "initialize"
    )
    assert "initializationOptions" not in initialize["params"]
    assert diagnostics[0]["path"] == "main.rs"
    assert not any(
        item.get("method") == "textDocument/diagnostic" for item in journal
    )


def test_rust_mode_restarts_for_a_different_detached_file(tmp_path):
    first = tmp_path / "first.rs"
    second = tmp_path / "second.rs"
    first.write_text("fn first() {}\n")
    second.write_text("fn second() {}\n")
    mode, journal_path = make_mode(tmp_path)

    with mode:
        assert mode.diagnostics(first, cancel=Cancellation())
        assert mode.diagnostics(second, cancel=Cancellation())

    journal = read_journal(journal_path)
    initializations = [
        item for item in journal if item.get("method") == "initialize"
    ]
    assert [
        item["params"]["initializationOptions"]["linkedProjects"]
        for item in initializations
    ] == [[str(first)], [str(second)]]
