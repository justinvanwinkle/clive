from functools import partial

import pytest

from clive import app
from clive.configuration import load_config
from clive.mode_router import ModeError
from clive.modes.lsp import LspLanguageServer
from clive.providers.codex_auth import CredentialStore
from clive.session.ownership import ResourceOwner
from clive.terminal.screen import TerminalScreen
from clive.tools.mcp_service import McpService
from clive.worker_thread import Shutdown
from tests.tool_server import run_tool


class ToolModel:
    supports_tools = True


class StartupMode:
    def __init__(self):
        self.discovered = False
        self.closed = False

    def declared_capabilities(self):
        self.discovered = True
        return (
            {
                "server": "test-python",
                "extensions": [".py", ".pyi"],
                "capabilities": {"hoverProvider": True},
                "position_encoding": "utf-16",
            },
        )

    def initialize_capabilities(self):
        message = "startup must not probe or install language servers"
        raise AssertionError(message)

    def notify_changes(self, event, *, cancel=None):
        return {}

    def diagnostics(self, path, *, cancel):
        return []

    def request_lsp(
        self,
        server_name,
        method,
        params,
        *,
        path=None,
        source_text=None,
        cancel=None,
    ):
        assert self.discovered
        return {"contents": "known symbol"}

    def close(self):
        self.closed = True


def test_failed_tool_composition_closes_owned_resources(tmp_path, monkeypatch):
    class Transport:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    mode = StartupMode()
    transport = Transport()
    config_path = tmp_path / "config.toml"
    config_path.write_text("")
    monkeypatch.setattr(app, "_create_modes", lambda *_args: (mode,))
    monkeypatch.setattr(
        app,
        "McpService",
        partial(McpService, transport_factory=lambda *_args, **_kw: transport),
    )

    def fail_filter(*_args, **_kwargs):
        assert mode.discovered
        message = "result filter unavailable"
        raise OSError(message)

    monkeypatch.setattr(app, "ToolResultFilter", fail_filter)
    owner = ResourceOwner()
    with (
        load_config(config_path, workspace=tmp_path) as config,
        Shutdown() as shutdown,
    ):
        try:
            with pytest.raises(OSError, match="result filter unavailable"):
                app._compose_tools(
                    config,
                    ToolModel(),
                    tmp_path,
                    TerminalScreen(),
                    shutdown,
                    owner=owner,
                    codex_store=CredentialStore(tmp_path / "codex-auth.json"),
                )
        finally:
            owner.close()

    assert mode.closed
    assert transport.closed


@pytest.fixture
def tool_lifetime():
    with Shutdown() as shutdown:
        owner = ResourceOwner()
        try:
            yield owner, shutdown
        finally:
            owner.close()


def test_lsp_tools_are_in_first_catalog_and_stay_fixed(
    tmp_path, monkeypatch, tool_lifetime
):
    config_path = tmp_path / "config.toml"
    config_path.write_text("")
    mode = StartupMode()
    monkeypatch.setattr(app, "_create_modes", lambda *_args: (mode,))
    owner, shutdown = tool_lifetime
    with load_config(config_path, workspace=tmp_path) as config:
        client, _modes, _external = app._compose_tools(
            config,
            ToolModel(),
            tmp_path,
            TerminalScreen(),
            shutdown,
            owner=owner,
            codex_store=CredentialStore(tmp_path / "codex-auth.json"),
        )
        tools = client.responses_tools()
        assert mode.discovered
        hover = next(tool for tool in tools if tool["name"] == "lsp_hover")
        assert ".py" in hover["description"]
        assert ".pyi" in hover["description"]
        (tmp_path / "new.ts").write_text("const x = 1\n")
        assert client.responses_tools() == tools
        assert not any(tool["name"].startswith("python_") for tool in tools)


class UninstalledMode(StartupMode):
    def request_lsp(
        self,
        server_name,
        method,
        params,
        *,
        path=None,
        source_text=None,
        cancel=None,
    ):
        message = "language server executable is missing"
        raise ModeError(message)


def test_missing_server_does_not_trigger_installation_at_startup(
    tmp_path, monkeypatch, capsys, tool_lifetime
):
    path = tmp_path / "config.toml"
    path.write_text("")
    monkeypatch.setattr(
        app, "_create_modes", lambda *_args: (UninstalledMode(),)
    )
    owner, shutdown = tool_lifetime
    with load_config(path, workspace=tmp_path) as config:
        client, _modes, _external = app._compose_tools(
            config,
            ToolModel(),
            tmp_path,
            TerminalScreen(),
            shutdown,
            owner=owner,
            codex_store=CredentialStore(tmp_path / "codex-auth.json"),
        )
        tools = client.responses_tools()
        tool_ids = {tool["name"] for tool in tools}
        assert "fs" in tool_ids
        assert "lsp_hover" in tool_ids
        assert capsys.readouterr().err == ""
        source = tmp_path / "source.py"
        source.write_text("value = 1\n")
        result = run_tool(
            client,
            "lsp_hover",
            {
                "path": str(source),
                "line": 1,
                "character": 1,
                "expect": {"expected_bytes": 1000},
            },
        )
        assert "executable is missing" in result.text
        assert client.responses_tools() == tools


def test_default_catalog_never_starts_language_servers(
    tmp_path, monkeypatch, tool_lifetime
):
    def forbidden_start(*_args):
        message = "catalog construction attempted language-server startup"
        raise AssertionError(message)

    monkeypatch.setattr(LspLanguageServer, "_start", forbidden_start)
    path = tmp_path / "config.toml"
    path.write_text("")
    owner, shutdown = tool_lifetime
    with load_config(path, workspace=tmp_path) as config:
        client, workspace_modes, _external = app._compose_tools(
            config,
            ToolModel(),
            tmp_path,
            TerminalScreen(),
            shutdown,
            owner=owner,
            codex_store=CredentialStore(tmp_path / "codex-auth.json"),
        )
        tools = client.responses_tools()
        definition = next(
            tool for tool in tools if tool["name"] == "lsp_goto_definition"
        )
        for suffix in (".py", ".ts", ".rs", ".go"):
            assert suffix in definition["description"]
        assert workspace_modes is not None
        assert all(
            server._process is None
            for directory in (None, tmp_path)
            for mode in workspace_modes.modes(directory)
            for server in mode._servers
        )
