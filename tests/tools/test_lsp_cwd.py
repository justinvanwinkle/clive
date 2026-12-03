import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from clive.editing.lsp_proposals import LspEditProposals
from clive.editing.undo import UndoManager
from clive.modes.python import PythonMode
from clive.tools.lsp import create_lsp_tools
from clive.tools.server import ToolClient
from clive.worker_thread import Shutdown
from clive.workspace_modes import WorkspaceModes
from tests.tool_server import execute_tool
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool


def response_value(response):
    return response.details


def workspace_registry(tmp_path, root, shutdown):
    server = tmp_path / "server.py"
    project = Path(__file__).parents[2]
    server.write_text(
        "import os, sys\n"
        f"sys.path.insert(0, {str(project)!r})\n"
        "from tests.modes.fake_lsp_server import read_message, reply\n"
        "stdin, stdout = sys.stdin.buffer, sys.stdout.buffer\n"
        "initial = None\n"
        "while message := read_message(stdin):\n"
        "    method = message.get('method')\n"
        "    if method == 'initialize':\n"
        "        initial = message['params']\n"
        "        reply(stdout, message['id'], {'capabilities': "
        "{'workspaceSymbolProvider': True, 'hoverProvider': True, "
        "'documentSymbolProvider': True, "
        "'renameProvider': {'prepareProvider': True}}})\n"
        "    elif method == 'workspace/symbol':\n"
        "        reply(stdout, message['id'], "
        "{'cwd': os.getcwd(), 'pid': os.getpid(), 'initial': initial, "
        "'params': message['params']})\n"
        "    elif method == 'textDocument/documentSymbol':\n"
        "        span = {'start': {'line': 0, 'character': 0}, "
        "'end': {'line': 0, 'character': 3}}\n"
        "        reply(stdout, message['id'], [{'name': 'old', 'kind': 13, "
        "'range': span, 'selectionRange': span}])\n"
        "    elif method == 'textDocument/prepareRename':\n"
        "        reply(stdout, message['id'], "
        "{'start': {'line': 0, 'character': 0}, "
        "'end': {'line': 0, 'character': 3}})\n"
        "    elif method == 'textDocument/rename':\n"
        "        params = message['params']\n"
        "        edit = {'range': {'start': {'line': 0, 'character': 0}, "
        "'end': {'line': 0, 'character': 3}}, 'newText': params['newName']}\n"
        "        reply(stdout, message['id'], "
        "{'changes': {params['textDocument']['uri']: [edit]}})\n"
        "    elif method == 'textDocument/diagnostic':\n"
        "        reply(stdout, message['id'], {'items': [{'range': "
        "{'start': {'line': 0, 'character': 0}, "
        "'end': {'line': 0, 'character': 3}}, 'severity': 3, "
        "'message': os.getcwd()}]})\n"
    )

    def factory(directory):
        return (
            PythonMode(
                directory,
                [sys.executable, str(server)],
                shutdown=shutdown,
                reader_shutdown_timeout_seconds=1,
                request_timeout_seconds=2,
            ),
        )

    return WorkspaceModes(root, factory)


def test_workspace_request_uses_selected_process_and_initialize_root(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    for directory in (first, second):
        directory.mkdir()
        (directory / "source.py").write_text("value = 1\n")
    with (
        Shutdown() as shutdown,
        workspace_registry(tmp_path, first, shutdown) as registry,
    ):
        tool = next(
            item
            for item in create_lsp_tools(
                first,
                registry.endpoints(),
                workspace_modes=registry,
                proposals=LspEditProposals(tmp_path),
            )
            if item.name == "lsp_workspace_symbols"
        )
        for directory, override in (
            (first, None),
            (second, "../second"),
            (first, str(first)),
        ):
            response = response_value(
                execute_tool(
                    tool,
                    {
                        "path": "source.py",
                        "query": "value",
                        "cwd": override or ".",
                    },
                    directory=first,
                )
            )
            result = response["results"][0]["result"]
            assert response["cwd"] == str(directory)
            assert result["cwd"] == str(directory)
            assert result["initial"]["rootUri"] == directory.as_uri()
            assert result["initial"]["workspaceFolders"] == [
                {"name": directory.name, "uri": directory.as_uri()}
            ]
            assert result["params"] == {"query": "value"}
        assert registry.modes(first)[0] is not registry.modes(second)[0]


def test_recreated_workspace_starts_server_in_the_new_directory(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "source.py"
    source.write_text("value = 1\n")
    with (
        Shutdown() as shutdown,
        workspace_registry(tmp_path, workspace, shutdown) as registry,
    ):
        tool = next(
            item
            for item in create_lsp_tools(
                workspace,
                registry.endpoints(),
                workspace_modes=registry,
                proposals=LspEditProposals(tmp_path),
            )
            if item.name == "lsp_workspace_symbols"
        )
        arguments = {"path": "source.py", "query": "value"}
        first = response_value(
            execute_tool(tool, arguments, directory=workspace)
        )["results"][0]["result"]
        source.unlink()
        workspace.rmdir()
        workspace.mkdir()
        source.write_text("value = 2\n")

        response = response_value(
            execute_tool(tool, arguments, directory=workspace)
        )
        assert "error" not in response, response
        second = response["results"][0]["result"]
        assert second["cwd"] == str(workspace)
        assert second["initial"]["rootUri"] == workspace.as_uri()
        assert second["pid"] != first["pid"]


def test_recreated_workspace_does_not_interrupt_an_active_mode(tmp_path):
    class Mode:
        def __init__(self):
            self.started = threading.Event()
            self.release = threading.Event()
            self.closed = threading.Event()

        def work(self):
            self.started.set()
            if not self.release.wait(5):
                message = "active mode was not released"
                raise TimeoutError(message)
            if self.closed.is_set():
                message = "active mode was closed"
                raise RuntimeError(message)
            return "finished"

        def close(self):
            self.closed.set()

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # A running server retains its original directory inode through its cwd.
    directory_fd = os.open(workspace, os.O_RDONLY)
    try:
        registry = WorkspaceModes(workspace, lambda _directory: (Mode(),))
        with registry:
            old_mode = registry.modes()[0]
            with ThreadPoolExecutor(max_workers=1) as executor:
                active = executor.submit(old_mode.work)
                try:
                    assert old_mode.started.wait(5)
                    workspace.rmdir()
                    workspace.mkdir()
                    registry.modes()
                finally:
                    old_mode.release.set()
                assert active.result(timeout=5) == "finished"
    finally:
        os.close(directory_fd)


def test_rename_uses_selected_workspace_for_edits_diagnostics_and_undo(
    tmp_path,
):
    first = tmp_path / "first"
    second = tmp_path / "second"
    for directory in (first, second):
        directory.mkdir()
        (directory / "source.py").write_text("old = 1\n")
    proposals = LspEditProposals(tmp_path / "proposals")
    with (
        Shutdown() as shutdown,
        workspace_registry(tmp_path, first, shutdown) as registry,
    ):
        server = make_builtin_server(
            first,
            UndoManager(tmp_path / "undo"),
            lsp_proposals=proposals,
            lsp_intent_endpoints=registry.endpoints(),
            workspace_modes=registry,
        )
        client = ToolClient(server)
        renamed = json.loads(
            run_tool(
                client,
                "lsp_rename_symbol",
                {
                    "path": "source.py",
                    "cwd": str(second),
                    "symbol": "old",
                    "new_name": "new",
                    "key": "rename",
                    "expect": {"expected_bytes": 20000},
                },
            ).text
        )
        assert renamed["status"] == "applied"
        assert renamed["cwd"] == str(second)
        assert (first / "source.py").read_text() == "old = 1\n"
        assert (second / "source.py").read_text() == "new = 1\n"
        diagnostics = renamed["diagnostics"][str(second / "source.py")]
        assert any(item["message"] == str(second) for item in diagnostics)
        run_tool(
            client,
            "fs",
            {
                "cwd": str(first),
                "ops": [{"key": "undo", "op": "undo", "of": "rename"}],
                "expect": {"expected_bytes": 20000},
            },
        )
        assert (second / "source.py").read_text() == "old = 1\n"


def test_registry_close_releases_all_modes_and_prevents_reopening(tmp_path):
    class Mode:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

        def declared_capabilities(self):
            return ()

    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    registry = WorkspaceModes(first, lambda _directory: (Mode(),))
    first_mode = registry.modes(first)[0]
    second_mode = registry.modes(second)[0]
    registry.close()
    assert first_mode.closed
    assert second_mode.closed
    with pytest.raises(RuntimeError, match="closed"):
        registry.modes(first)


def test_registry_failure_to_create_does_not_install_partial_workspace(
    tmp_path,
):
    class Factory:
        def __init__(self):
            self.failing = True

        def __call__(self, _directory):
            if self.failing:
                message = "invalid workspace settings"
                raise ValueError(message)
            return ()

    factory = Factory()
    registry = WorkspaceModes(tmp_path, factory)
    with registry:
        with pytest.raises(ValueError, match="invalid workspace"):
            registry.modes()
        factory.failing = False
        assert registry.modes() == ()
