import json
import sys
import time
from pathlib import Path

import pytest

from clive.modes.python import _display_diagnostic_path
from clive.modes.python import DEFAULT_REQUEST_TIMEOUT_SECONDS
from clive.modes.python import LspError
from clive.modes.python import PythonMode

FAKE_SERVER = Path(__file__).parent / "fake_lsp_server.py"

EXPECTED_RANGE = {
    "start": {"line": 0, "character": 0},
    "end": {"line": 0, "character": 4},
}


@pytest.fixture
def make_mode(tmp_path):
    def make(mode, configuration_items=1, **kwargs):
        journal_path = tmp_path / "journal.jsonl"
        command = [
            sys.executable,
            str(FAKE_SERVER),
            str(journal_path),
            mode,
            str(configuration_items),
        ]
        kwargs.setdefault(
            "request_timeout_seconds", DEFAULT_REQUEST_TIMEOUT_SECONDS
        )
        return PythonMode(tmp_path, command, **kwargs), journal_path

    return make


def read_journal(journal_path):
    return [
        json.loads(line)
        for line in journal_path.read_text(encoding="utf-8").splitlines()
    ]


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


def test_diagnostics_normalizes_pull_results(make_mode, tmp_path):
    file_path = tmp_path / "file.py"
    file_path.write_text("x = 1\n")
    mode, _ = make_mode("pull")

    with mode:
        diagnostics = mode.diagnostics(file_path)

    assert diagnostics == [expected_diagnostic("file.py")]


def test_push_diagnostics_serve_as_pull_fallback(make_mode, tmp_path):
    file_path = tmp_path / "file.py"
    file_path.write_text("x = 1\n")
    mode, _ = make_mode("push")

    with mode:
        diagnostics = mode.diagnostics(file_path)

    assert diagnostics == [expected_diagnostic("file.py")]


def test_notify_changes_returns_diagnostics_per_python_file(
    make_mode, tmp_path
):
    file_path = tmp_path / "file.py"
    file_path.write_text("x = 1\n")
    mode, journal_path = make_mode("pull")
    event = {"changes": [{"path": str(file_path), "kind": "created"}]}

    with mode:
        diagnostics = mode.notify_changes(event)

    resolved = str(file_path.resolve())
    assert diagnostics == {resolved: [expected_diagnostic("file.py")]}
    methods = journal_methods(journal_path)
    assert "textDocument/didOpen" in methods


def test_multiple_servers_contribute_diagnostics(tmp_path):
    file_path = tmp_path / "file.py"
    file_path.write_text("x = 1\n")
    first_journal = tmp_path / "first.jsonl"
    second_journal = tmp_path / "second.jsonl"
    first_command = [
        sys.executable,
        str(FAKE_SERVER),
        str(first_journal),
        "pull",
        "1",
    ]
    second_command = [
        sys.executable,
        str(FAKE_SERVER),
        str(second_journal),
        "pull",
        "1",
    ]
    mode = PythonMode(
        tmp_path,
        first_command,
        request_timeout_seconds=DEFAULT_REQUEST_TIMEOUT_SECONDS,
        servers=[{
            "name": "second",
            "command": second_command,
            "diagnostics_kind": "pull",
        }],
    )

    with mode:
        diagnostics = mode.diagnostics(file_path)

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
            request_timeout_seconds=DEFAULT_REQUEST_TIMEOUT_SECONDS,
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
        mode.notify_changes(event)
        file_path.write_text("x = 2\n")
        mode.notify_changes(event)

    journal = read_journal(journal_path)
    opens = [
        entry
        for entry in journal
        if entry.get("method") == "textDocument/didOpen"
    ]
    changes = [
        entry
        for entry in journal
        if entry.get("method") == "textDocument/didChange"
    ]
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
        mode.notify_changes({
            "changes": [{"path": str(old_path), "kind": "created"}]
        })
        old_path.rename(new_path)
        mode.notify_changes({
            "changes": [
                {
                    "path": str(old_path),
                    "kind": "moved",
                    "moved_to": str(new_path),
                }
            ]
        })

    journal = read_journal(journal_path)
    closes = [
        entry
        for entry in journal
        if entry.get("method") == "textDocument/didClose"
    ]
    assert len(closes) == 1
    closed_uri = closes[0]["params"]["textDocument"]["uri"]
    assert closed_uri == old_path.resolve().as_uri()
    opened_uris = [
        entry["params"]["textDocument"]["uri"]
        for entry in journal
        if entry.get("method") == "textDocument/didOpen"
    ]
    assert new_path.resolve().as_uri() in opened_uris


@pytest.mark.parametrize("requested", [1, 2, 3])
def test_configuration_reply_carries_one_entry_per_requested_item(
    make_mode, tmp_path, requested
):
    """A short reply makes ty panic and exit, losing all diagnostics."""
    file_path = tmp_path / "file.py"
    file_path.write_text("x = 1\n")
    mode, journal_path = make_mode("pull", configuration_items=requested)

    with mode:
        diagnostics = mode.diagnostics(file_path)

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
        diagnostics = mode.notify_changes({
            "changes": [{"path": str(notes), "kind": "created"}]
        })
        assert mode.diagnostics(notes) is None

    assert diagnostics == {}
    assert not journal_path.exists()


def test_server_crash_mid_request_raises_lsp_error(make_mode, tmp_path):
    file_path = tmp_path / "file.py"
    file_path.write_text("x = 1\n")
    mode, _ = make_mode("crash")

    with mode:
        with pytest.raises(LspError, match="stopped"):
            mode.diagnostics(file_path)
        assert mode._server._process is None


def test_server_restarts_after_a_crash(make_mode, tmp_path):
    file_path = tmp_path / "file.py"
    file_path.write_text("x = 1\n")
    mode, journal_path = make_mode("crash_once")

    with mode:
        with pytest.raises(LspError):
            mode.diagnostics(file_path)
        diagnostics = mode.diagnostics(file_path)

    assert diagnostics == [expected_diagnostic("file.py")]
    initializes = journal_methods(journal_path).count("initialize")
    assert initializes == 2


def test_unresponsive_server_times_out_and_is_killed(make_mode, tmp_path):
    file_path = tmp_path / "file.py"
    file_path.write_text("x = 1\n")
    mode, _ = make_mode("wedge", request_timeout_seconds=0.5)

    with mode:
        with pytest.raises(LspError, match="respond"):
            mode.diagnostics(file_path)
        assert mode._server._process is None


def test_close_returns_promptly_when_server_ignores_shutdown(
    make_mode, tmp_path
):
    file_path = tmp_path / "file.py"
    file_path.write_text("x = 1\n")
    mode, _ = make_mode("wedge_shutdown", request_timeout_seconds=0.5)
    assert mode.diagnostics(file_path)

    started = time.monotonic()
    mode.close()

    assert time.monotonic() - started < 3
    assert mode._server._process is None


def test_close_performs_the_shutdown_handshake_and_is_idempotent(
    make_mode, tmp_path
):
    file_path = tmp_path / "file.py"
    file_path.write_text("x = 1\n")
    mode, journal_path = make_mode("pull")
    mode.diagnostics(file_path)

    mode.close()
    mode.close()

    assert "shutdown" in journal_methods(journal_path)
    assert mode._server._process is None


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
