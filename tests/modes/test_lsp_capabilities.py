import queue
import sys
import threading
from pathlib import Path

import pytest

from clive.modes.lsp import LspError
from clive.modes.lsp import LspMode
from clive.providers.http import Cancellation
from clive.worker_thread import Shutdown


def test_capabilities_are_declared_without_starting_or_installing(tmp_path):
    def unavailable():
        message = "capability declarations performed startup"
        raise AssertionError(message)

    with Shutdown() as shutdown:
        mode = LspMode(
            tmp_path,
            unavailable,
            {".go": "go"},
            "push",
            "Go",
            shutdown=shutdown,
            reader_shutdown_timeout_seconds=1,
            request_timeout_seconds=1,
            pre_install=unavailable,
        )
        records = mode.declared_capabilities()
        assert records[0]["extensions"] == [".go"]
        assert records[0]["capabilities"]["definitionProvider"] is True
        assert records[0]["capabilities"]["typeHierarchyProvider"] is True
        assert mode._servers[0]._owner is None
        records[0]["capabilities"].clear()
        assert mode.declared_capabilities()[0]["capabilities"]
        mode.close()


def test_unknown_server_declares_only_diagnostic_integration(tmp_path):
    with Shutdown() as shutdown:
        mode = LspMode(
            tmp_path,
            ["not-installed"],
            {".py": "python"},
            "push",
            "custom",
            shutdown=shutdown,
            reader_shutdown_timeout_seconds=1,
            request_timeout_seconds=1,
        )
        record = mode.declared_capabilities()[0]
        assert record["capabilities"] == {}
        assert record["diagnostics_kind"] == "push"
        assert mode._servers[0]._owner is None
        mode.close()


def test_lazy_install_has_its_own_budget_before_lsp_request(tmp_path):
    installing = threading.Event()
    release = threading.Event()
    returned = threading.Event()
    results = queue.Queue()

    def install():
        installing.set()
        assert release.wait(2)

    with Shutdown() as shutdown:
        mode = LspMode(
            Path.cwd(),
            [
                sys.executable,
                "-m",
                "tests.modes.lsp_operations_server",
                str(tmp_path / "journal"),
                "normal",
            ],
            {".py": "python"},
            "pull",
            "ty",
            shutdown=shutdown,
            reader_shutdown_timeout_seconds=1,
            request_timeout_seconds=0.15,
            pre_install=install,
        )

        def request():
            try:
                results.put(
                    mode.request_lsp(
                        "ty", "textDocument/hover", {}, cancel=Cancellation()
                    )
                )
            finally:
                returned.set()

        thread = threading.Thread(target=request)
        with mode:
            thread.start()
            try:
                assert installing.wait(1)
                assert not returned.wait(0.25)
            finally:
                release.set()
            assert results.get(timeout=1) == {"contents": "hello"}
            thread.join(1)
            assert not thread.is_alive()


def test_precancelled_request_does_not_install_or_start(tmp_path):
    def install():
        message = "cancelled operation attempted installation"
        raise AssertionError(message)

    cancel = Cancellation()
    cancel.cancel()
    with Shutdown() as shutdown:
        mode = LspMode(
            tmp_path,
            ["not-installed"],
            {".go": "go"},
            "push",
            "Go",
            shutdown=shutdown,
            reader_shutdown_timeout_seconds=1,
            request_timeout_seconds=1,
            pre_install=install,
        )
        with mode, pytest.raises(LspError, match="interrupted"):
            mode.request_lsp("Go", "textDocument/hover", {}, cancel=cancel)
        assert mode._servers[0]._owner is None
