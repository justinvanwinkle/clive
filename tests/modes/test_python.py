from pathlib import Path

import pytest

from clive.modes.lsp import _display_diagnostic_path
from clive.modes.lsp import LspError
from clive.modes.python import PythonMode
from clive.providers.http import Cancellation
from clive.worker_thread import Shutdown
from clive.worker_thread import StreamReaderThread
from tests.modes.fake_lsp_server import fake_lsp_command
from tests.modes.fake_lsp_server import read_journal

EXPECTED_RANGE = {
    "start": {"line": 0, "character": 0},
    "end": {"line": 0, "character": 4},
}


@pytest.fixture
def make_mode(tmp_path):
    def make(mode, configuration_items=1, **kwargs):
        journal_path = tmp_path / "journal.jsonl"
        command = fake_lsp_command(journal_path, mode, configuration_items)
        kwargs.setdefault("request_timeout_seconds", 60)
        kwargs.setdefault("shutdown", Shutdown())
        kwargs.setdefault("reader_shutdown_timeout_seconds", 1)
        return PythonMode(tmp_path, command, **kwargs), journal_path

    return make


@pytest.fixture
def python_file(tmp_path):
    path = tmp_path / "file.py"
    path.write_text("x = 1\n")
    return path


def journal_methods(journal_path):
    return [entry.get("method") for entry in read_journal(journal_path)]


def expected_diagnostic(path):
    return {
        "path": str(path),
        "range": EXPECTED_RANGE,
        "severity": 2,
        "code": "fake-warning",
        "message": "fake diagnostic",
        "related_information": [],
    }


@pytest.mark.parametrize("server_mode", ["pull", "push"])
def test_diagnostics_normalizes_pull_results_and_push_fallback(
    make_mode, python_file, server_mode
):
    mode, _ = make_mode(server_mode)

    with mode:
        diagnostics = mode.diagnostics(python_file, cancel=Cancellation())
        reader = mode._servers[0]._reader

    assert diagnostics == [expected_diagnostic("file.py")]
    assert isinstance(reader, StreamReaderThread)
    assert reader.wait_finished(timeout=1)


def test_notify_changes_returns_diagnostics_per_python_file(
    make_mode, python_file
):
    mode, journal_path = make_mode("pull")
    event = {"changes": [{"path": str(python_file), "kind": "created"}]}

    with mode:
        diagnostics = mode.notify_changes(event, cancel=Cancellation())

    resolved = str(python_file.resolve())
    assert diagnostics == {resolved: [expected_diagnostic("file.py")]}
    methods = journal_methods(journal_path)
    assert "textDocument/didOpen" in methods


def test_multiple_servers_contribute_diagnostics(tmp_path, python_file):
    first_journal = tmp_path / "first.jsonl"
    second_journal = tmp_path / "second.jsonl"
    mode = PythonMode(
        tmp_path,
        fake_lsp_command(first_journal, "pull"),
        shutdown=Shutdown(),
        reader_shutdown_timeout_seconds=1,
        request_timeout_seconds=60,
        servers=[
            {
                "name": "second",
                "command": fake_lsp_command(second_journal, "pull"),
                "diagnostics_kind": "pull",
            }
        ],
    )

    with mode:
        diagnostics = mode.diagnostics(python_file, cancel=Cancellation())

    expected = expected_diagnostic("file.py")
    assert diagnostics == [expected, expected]
    assert "textDocument/diagnostic" in journal_methods(first_journal)
    assert "textDocument/diagnostic" in journal_methods(second_journal)


@pytest.mark.parametrize(
    ("server", "message"),
    [
        ({}, "needs name, command, and diagnostics_kind"),
        (
            {"name": "ruff", "command": [], "diagnostics_kind": "pull"},
            "command must be a non-empty string array",
        ),
        (
            {
                "name": "ruff",
                "command": ["ruff", "server"],
                "diagnostics_kind": "other",
            },
            "diagnostics_kind must be pull or push",
        ),
    ],
)
def test_additional_server_configuration_is_validated(
    tmp_path, server, message
):
    with pytest.raises(ValueError, match=message):
        PythonMode(
            tmp_path,
            ["ty", "server"],
            shutdown=Shutdown(),
            reader_shutdown_timeout_seconds=1,
            request_timeout_seconds=60,
            servers=[server],
        )


def test_repeated_syncs_open_once_then_send_increasing_versions(
    make_mode, tmp_path
):
    file_path = tmp_path / "file.py"
    mode, journal_path = make_mode("pull")
    event = {"changes": [{"path": str(file_path), "kind": "modified"}]}

    with mode:
        file_path.write_text("x = 1\n")
        mode.notify_changes(event, cancel=Cancellation())
        file_path.write_text("x = 2\n")
        mode.notify_changes(event, cancel=Cancellation())

    opens = read_journal(journal_path, method="textDocument/didOpen")
    changes = read_journal(journal_path, method="textDocument/didChange")
    assert len(opens) == 1
    assert opens[0]["params"]["textDocument"]["version"] == 0
    versions = [entry["params"]["textDocument"]["version"] for entry in changes]
    assert versions == sorted(set(versions))
    assert changes[-1]["params"]["contentChanges"] == [{"text": "x = 2\n"}]


def test_move_closes_the_source_and_opens_the_destination(make_mode, tmp_path):
    old_path = tmp_path / "old.py"
    new_path = tmp_path / "new.py"
    old_path.write_text("x = 1\n")
    mode, journal_path = make_mode("pull")

    with mode:
        mode.notify_changes(
            {"changes": [{"path": str(old_path), "kind": "created"}]},
            cancel=Cancellation(),
        )
        old_path.rename(new_path)
        mode.notify_changes(
            {
                "changes": [
                    {
                        "path": str(old_path),
                        "kind": "moved",
                        "moved_to": str(new_path),
                    }
                ]
            },
            cancel=Cancellation(),
        )

    closes = read_journal(journal_path, method="textDocument/didClose")
    assert len(closes) == 1
    closed_uri = closes[0]["params"]["textDocument"]["uri"]
    assert closed_uri == old_path.resolve().as_uri()
    opened_uris = [
        entry["params"]["textDocument"]["uri"]
        for entry in read_journal(journal_path, method="textDocument/didOpen")
    ]
    assert new_path.resolve().as_uri() in opened_uris


@pytest.mark.parametrize("requested", [1, 2, 3])
def test_configuration_reply_carries_one_entry_per_requested_item(
    make_mode, python_file, requested
):
    """A short reply makes ty panic and exit, losing all diagnostics."""
    mode, journal_path = make_mode("pull", configuration_items=requested)

    with mode:
        diagnostics = mode.diagnostics(python_file, cancel=Cancellation())

    assert diagnostics == [expected_diagnostic("file.py")]
    replies = [
        entry
        for entry in read_journal(journal_path)
        if entry.get("id") == 1000 and "method" not in entry
    ]
    assert replies == [
        {"jsonrpc": "2.0", "id": 1000, "result": [None] * requested}
    ]


def test_non_python_changes_never_start_the_server(make_mode, tmp_path):
    notes = tmp_path / "notes.txt"
    notes.write_text("hello\n")
    mode, journal_path = make_mode("pull")

    with mode:
        diagnostics = mode.notify_changes(
            {"changes": [{"path": str(notes), "kind": "created"}]},
            cancel=Cancellation(),
        )
        assert mode.diagnostics(notes, cancel=Cancellation()) is None

    assert diagnostics == {}
    assert not journal_path.exists()


@pytest.mark.parametrize(
    ("server_mode", "timeout", "message"),
    [("crash", 60, "stopped"), ("wedge", 0.1, "respond")],
    ids=["crashed", "unresponsive"],
)
def test_failed_request_raises_lsp_error_and_clears_process(
    make_mode, python_file, server_mode, timeout, message
):
    mode, _ = make_mode(server_mode, request_timeout_seconds=timeout)

    with mode:
        with pytest.raises(LspError, match=message):
            mode.diagnostics(python_file, cancel=Cancellation())
        assert mode._servers[0]._process is None


def test_server_restarts_after_a_crash(make_mode, python_file):
    mode, journal_path = make_mode("crash_once")

    with mode:
        with pytest.raises(LspError):
            mode.diagnostics(python_file, cancel=Cancellation())
        diagnostics = mode.diagnostics(python_file, cancel=Cancellation())

    assert diagnostics == [expected_diagnostic("file.py")]
    initializes = journal_methods(journal_path).count("initialize")
    assert initializes == 2


def test_close_does_not_wait_for_server_shutdown_handshake(
    make_mode, python_file
):
    mode, journal_path = make_mode("wedge_shutdown")
    assert mode.diagnostics(python_file, cancel=Cancellation())
    reader = mode._servers[0]._reader

    mode.close()

    assert mode._servers[0]._process is None
    assert isinstance(reader, StreamReaderThread)
    assert reader.wait_finished(timeout=1)
    assert "shutdown" not in journal_methods(journal_path)


def test_close_is_idempotent(make_mode, python_file):
    mode, journal_path = make_mode("pull")
    mode.diagnostics(python_file, cancel=Cancellation())

    mode.close()
    mode.close()

    assert "shutdown" not in journal_methods(journal_path)
    assert mode._servers[0]._process is None


def test_diagnostic_path_allows_one_parent_level(tmp_path):
    root = tmp_path / "workspace"
    path = tmp_path / "sibling" / "file.py"

    assert _display_diagnostic_path(root, path) == "../sibling/file.py"


def test_diagnostic_path_uses_home_abbreviation_before_parent_relative():
    home = Path.home()
    root = home / "workspace"
    path = home / "sibling" / "file.py"

    assert _display_diagnostic_path(root, path) == "~/sibling/file.py"


def test_diagnostic_path_outside_parent_and_home_stays_absolute(tmp_path):
    root = tmp_path / "workspace"
    path = tmp_path.parent / "outside" / "file.py"

    assert _display_diagnostic_path(root, path) == str(path.resolve())


def test_diagnostic_path_does_not_traverse_above_home():
    home = Path.home()
    path = home.parent / "file.py"

    assert _display_diagnostic_path(home, path) == str(path.resolve())
