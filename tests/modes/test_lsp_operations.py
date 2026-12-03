import queue
import sys
import threading
import time
from pathlib import Path

import pytest

from clive.lsp_documents import DocumentSnapshot
from clive.modes.lsp import LspError
from clive.modes.python import PythonMode
from clive.providers.http import Cancellation
from clive.worker_thread import Shutdown
from tests.modes.fake_lsp_server import read_journal


def make_mode(tmp_path, mode="normal", timeout=2):
    journal = tmp_path / "requests.jsonl"
    command = [
        sys.executable,
        "-m",
        "tests.modes.lsp_operations_server",
        str(journal),
        mode,
    ]
    return PythonMode(
        Path.cwd(),
        command,
        shutdown=Shutdown(),
        reader_shutdown_timeout_seconds=1,
        request_timeout_seconds=timeout,
    ), journal


def request(mode, method, params=None, **options):
    options.setdefault("cancel", Cancellation())
    return mode.request_lsp(
        "ty", method, {} if params is None else params, **options
    )


def request_with_documents(mode, method, path, **options):
    return mode.request_lsp_with_documents(
        "ty", method, {}, path=path, cancel=Cancellation(), **options
    )


def test_declares_capabilities_without_starting_a_server(tmp_path):
    mode, journal = make_mode(tmp_path)
    with mode:
        records = mode.declared_capabilities()
        assert records[0]["server"] == "ty"
        assert records[0]["extensions"] == [".py", ".pyi"]
        assert records[0]["capabilities"]["hoverProvider"] is True
        assert records[0]["position_encoding"] == "utf-16"
    assert not journal.exists()


def test_generic_request_synchronizes_file_and_preserves_native_result(
    tmp_path,
):
    mode, journal = make_mode(tmp_path, "apply")
    path = tmp_path / "source.py"
    path.write_text("name = 1\n")
    params = {
        "textDocument": {"uri": path.as_uri()},
        "position": {"line": 0, "character": 2},
    }
    with mode:
        mode.declared_capabilities()
        assert request(mode, "textDocument/definition", params, path=path) == [
            params
        ]
        # Drain the server request while making a subsequent request.
        request(mode, "textDocument/hover", params, path=path)
    records = read_journal(journal)
    assert any(item.get("method") == "textDocument/didOpen" for item in records)
    applied = [item for item in records if item.get("id") == "apply"]
    assert applied[0]["result"]["applied"] is False
    assert path.read_text() == "name = 1\n"


def test_notifications_do_not_extend_request_deadline(tmp_path):
    mode, _journal = make_mode(tmp_path, "hang", timeout=0.15)
    with mode:
        mode.declared_capabilities()
        started = time.monotonic()
        with pytest.raises(LspError, match=r"timed out|respond"):
            request(mode, "textDocument/hover")
        assert time.monotonic() - started < 0.7


def test_cancellation_interrupts_a_request_without_waiting_for_timeout(
    tmp_path,
):
    mode, _journal = make_mode(tmp_path, "hang")
    cancelled = Cancellation()
    result = queue.Queue()

    def request_hover():
        try:
            request(mode, "textDocument/hover", cancel=cancelled)
        except LspError as error:
            result.put(str(error))

    with mode:
        mode.declared_capabilities()
        thread = threading.Thread(target=request_hover)
        thread.start()
        cancelled.cancel()
        assert "interrupt" in result.get(timeout=0.5)
        thread.join(1)
        assert not thread.is_alive()


def test_cancellation_interrupts_change_synchronization(tmp_path):
    # The fake server never answers the diagnostic request that follows a
    # change, like the TypeScript server that held an fs batch for 60 s.
    mode, _journal = make_mode(tmp_path, "hang", timeout=30)
    changed = tmp_path / "changed.py"
    changed.write_text("x = 1\n")
    event = {"changes": [{"path": str(changed), "kind": "modified"}]}
    cancelled = Cancellation()
    started = threading.Event()
    result = queue.Queue()

    def synchronize():
        started.set()
        try:
            mode.notify_changes(event, cancel=cancelled)
        except LspError as error:
            result.put(str(error))

    with mode:
        thread = threading.Thread(target=synchronize)
        thread.start()
        started.wait(1)
        cancelled.cancel()
        assert "interrupt" in result.get(timeout=5)
        thread.join(1)
        assert not thread.is_alive()


def test_precancelled_change_synchronization_does_not_start(tmp_path):
    mode, journal = make_mode(tmp_path)
    changed = tmp_path / "changed.py"
    changed.write_text("x = 1\n")
    event = {"changes": [{"path": str(changed), "kind": "modified"}]}
    cancelled = Cancellation()
    cancelled.cancel()

    with mode, pytest.raises(LspError, match="interrupted"):
        mode.notify_changes(event, cancel=cancelled)

    assert not journal.exists()


@pytest.mark.parametrize("server_mode", ["shrink", "shrink-options"])
def test_restarted_server_cannot_shrink_published_capabilities(
    tmp_path, server_mode
):
    mode, _journal = make_mode(tmp_path, server_mode)
    with mode:
        assert (
            "hoverProvider" in mode.declared_capabilities()[0]["capabilities"]
        )
        with pytest.raises(LspError, match="stopped"):
            request(mode, "test/crash")
        with pytest.raises(LspError, match="capability mismatch"):
            request(mode, "textDocument/hover")


def test_unoffered_position_encoding_fails_during_startup(tmp_path):
    mode, _journal = make_mode(tmp_path, "utf8")
    with mode, pytest.raises(LspError, match="unoffered encoding"):
        request(mode, "textDocument/hover")


def test_concurrent_calls_keep_their_responses(tmp_path):
    mode, _journal = make_mode(tmp_path)
    results = queue.Queue()

    def request_definition(index):
        result = request(mode, "textDocument/definition", {"n": index})
        results.put((index, result))

    with mode:
        mode.declared_capabilities()
        threads = [
            threading.Thread(target=request_definition, args=(i,))
            for i in range(12)
        ]
        for thread in threads:
            thread.start()
        for _ in threads:
            index, result = results.get(timeout=2)
            assert result == [{"n": index}]
        for thread in threads:
            thread.join(1)
            assert not thread.is_alive()


def test_request_snapshots_preserve_raw_text_and_stable_document_versions(
    tmp_path,
):
    mode, journal = make_mode(tmp_path)
    path = tmp_path / "source.py"
    path.write_bytes(b"name = 1\r\n")
    with mode:
        _result, documents = request_with_documents(
            mode, "textDocument/hover", path
        )
        assert documents == {path.as_uri(): DocumentSnapshot(0, "name = 1\r\n")}
        documents[path.as_uri()] = DocumentSnapshot(0, "not retained")
        _result, unchanged = request_with_documents(
            mode, "textDocument/hover", path
        )
        assert unchanged[path.as_uri()].version == 0
        assert unchanged[path.as_uri()].text == "name = 1\r\n"
        path.write_bytes(b"name = 2\r\n")
        _result, changed = request_with_documents(
            mode, "textDocument/hover", path
        )
        assert changed[path.as_uri()] == DocumentSnapshot(1, "name = 2\r\n")
    opened = read_journal(journal, method="textDocument/didOpen")
    changes = read_journal(journal, method="textDocument/didChange")
    assert opened[0]["params"]["textDocument"]["text"] == "name = 1\n"
    assert len(changes) == 1


def test_pinned_query_rejects_changed_source_without_resetting_connection(
    tmp_path,
):
    mode, journal = make_mode(tmp_path)
    path = tmp_path / "source.py"
    original = "name = 1\r\n"
    changed = "other = 2\r\n"
    path.write_bytes(original.encode("utf-8"))
    with mode:
        request(mode, "textDocument/hover", path=path, source_text=original)
        path.write_bytes(changed.encode("utf-8"))
        with pytest.raises(LspError, match="source changed"):
            request_with_documents(
                mode, "textDocument/rename", path, source_text=original
            )
        _, documents = request_with_documents(
            mode, "textDocument/hover", path, source_text=changed
        )
    assert documents[path.as_uri()] == DocumentSnapshot(1, changed)
    assert not read_journal(journal, method="textDocument/rename")
