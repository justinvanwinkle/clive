import json

import pytest

from clive.editing.lsp_proposals import LspEditProposals
from clive.editing.undo import UndoManager
from clive.tools.lsp import create_lsp_tools
from clive.tools.mcp import CombinedToolClient
from clive.tools.mcp_service import McpCallTool
from clive.tools.result import ToolResult
from clive.tools.server import ToolClient
from clive.tools.tool import resolve_cwd
from clive.worker_thread import Shutdown
from tests.mcp_support import mcp_arguments
from tests.mcp_support import ResponseService
from tests.session.test_loop import tool_call
from tests.session.test_loop import ToolRoundsModel
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool
from tests.tools.test_lsp_cwd import workspace_registry

pytest_plugins = ("tests.session.test_loop",)


def directory_call(call_id, name, **arguments):
    return tool_call(
        call_id,
        name,
        {"key": call_id, "expect": {"expected_bytes": 10000}, **arguments},
    )


def test_session_tool_expectations_reject_output_and_prevent_invalid_calls(
    tmp_path, session_runner, builtin_tool_client
):
    target = tmp_path / "target"
    target.mkdir()
    for index in range(80):
        (tmp_path / f"report-entry-{index:02d}").touch()
    model = ToolRoundsModel([
        directory_call("bad-push", "pushd", path=str(target), expect={}),
        directory_call("bad-label", "pushd", path=str(target), key=False),
        directory_call("cwd", "pwd"),
        tool_call(
            "bounded-report",
            "session_info",
            {"key": "bounded-report", "expect": {"expected_bytes": 0}},
        ),
    ])

    _, conversation, _ = session_runner(
        "inspect\n/exit\n", model, tool_client=builtin_tool_client
    )

    results = {
        item["call_id"]: json.loads(item["output"])
        for item in json.loads(conversation)
        if item.get("type") == "function_call_output"
    }
    assert "expect is required" in results["bad-push"]["error"]
    assert "key must be a non-empty string" in results["bad-label"]["error"]
    assert results["cwd"]["cwd"] == str(tmp_path)
    rejected = results["bounded-report"]["rejected_tool_result"]
    assert rejected["exceeded"] == ["expected_bytes"]
    report = json.loads((tmp_path / rejected["output_file"]).read_text())
    assert any(entry["name"] == "report-entry-00" for entry in report["files"])


def test_agent_push_and_per_call_override_route_real_file_reads(
    tmp_path, session_runner
):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "sample.txt").write_text("first-directory-marker\n")
    (second / "sample.txt").write_text("second-directory-marker\n")
    tools = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )

    def read(call_id, **options):
        return tool_call(
            call_id,
            "fs",
            {
                "ops": [{"key": call_id, "op": "read", "path": "sample.txt"}],
                "expect": {"expected_bytes": 10000},
                **options,
            },
        )

    model = ToolRoundsModel([
        directory_call("push", "pushd", path=str(first)),
        read("default-first"),
        read("override-second", cwd=str(second)),
        read("still-first"),
    ])
    _output, conversation, _prefix = session_runner(
        "inspect directories\n/exit\n", model, tool_client=tools
    )
    results = {
        item["call_id"]: item["output"]
        for item in json.loads(conversation)
        if item.get("type") == "function_call_output"
    }
    assert json.loads(results["push"])["cwd"] == str(first)
    assert "first-directory-marker" in results["default-first"]
    assert "second-directory-marker" in results["override-second"]
    assert "first-directory-marker" not in results["override-second"]
    assert "second-directory-marker" not in results["still-first"]
    # A retained baseline can make the second read unchanged. Its result must
    # still identify the captured first directory rather than the override.
    assert str(first) in results["still-first"]


def test_agent_directory_stack_selects_and_reuses_language_servers(
    tmp_path, session_runner
):
    second = tmp_path / "second"
    second.mkdir()
    for directory in (tmp_path, second):
        (directory / "source.py").write_text("value = 1\n")

    def symbols(call_id, **options):
        return tool_call(
            call_id,
            "lsp_workspace_symbols",
            {
                "key": call_id,
                "path": "source.py",
                "query": "value",
                "expect": {"expected_bytes": 10000},
                **options,
            },
        )

    model = ToolRoundsModel([
        symbols("base-before"),
        directory_call("push", "pushd", path="second"),
        symbols("second"),
        directory_call("pop", "popd"),
        symbols("base-after"),
        symbols("override", cwd=str(second)),
        symbols("base-after-override"),
        directory_call("push-same", "pushd", path="."),
        symbols("same-directory"),
        directory_call("pop-same", "popd"),
        symbols("base-after-same"),
    ])
    with (
        Shutdown() as shutdown,
        workspace_registry(tmp_path, tmp_path, shutdown) as registry,
    ):
        endpoints = registry.endpoints()
        tools = ToolClient(
            make_builtin_server(
                tmp_path,
                UndoManager(tmp_path / "undo"),
                extra_tools=create_lsp_tools(
                    tmp_path,
                    endpoints,
                    workspace_modes=registry,
                    proposals=LspEditProposals(tmp_path),
                ),
                workspace_modes=registry,
            )
        )
        _output, conversation, _prefix = session_runner(
            "inspect language servers\n/exit\n", model, tool_client=tools
        )

    results = {
        item["call_id"]: json.loads(item["output"])
        for item in json.loads(conversation)
        if item.get("type") == "function_call_output"
    }
    assert results["push"]["cwd"] == str(second)
    assert results["pop"]["cwd"] == str(tmp_path)
    requests = {
        name: results[name]["results"][0]["result"]
        for name in (
            "base-before",
            "second",
            "base-after",
            "override",
            "base-after-override",
            "same-directory",
            "base-after-same",
        )
    }
    for name, result in requests.items():
        directory = second if name in {"second", "override"} else tmp_path
        assert results[name]["cwd"] == str(directory)
        assert result["cwd"] == str(directory)
        assert result["initial"]["rootUri"] == directory.as_uri()
        assert result["initial"]["workspaceFolders"] == [
            {"name": directory.name, "uri": directory.as_uri()}
        ]
    assert requests["second"]["pid"] != requests["base-before"]["pid"]
    assert requests["second"]["pid"] == requests["override"]["pid"]
    for name in (
        "base-after",
        "base-after-override",
        "same-directory",
        "base-after-same",
    ):
        assert requests[name]["pid"] == requests["base-before"]["pid"]


class NativeDirectoryService:
    def call(self, _name, arguments, cancel=None):
        details = {"directory": arguments["cwd"]}
        return {"structuredContent": details}


@pytest.mark.parametrize("cwd", ["remote/worktree", "/remote-only/worktree"])
def test_native_remote_directory_receives_unmodified_path(
    tmp_path, session_runner, cwd
):
    remote = McpCallTool(ResponseService(NativeDirectoryService()))
    tools = ToolClient(
        make_builtin_server(
            tmp_path, UndoManager(tmp_path / "undo"), extra_tools=(remote,)
        )
    )
    model = ToolRoundsModel([
        tool_call(
            "remote",
            "mcp_call",
            mcp_arguments(
                "remote",
                "directory",
                "revision",
                {"cwd": cwd},
                key="remote",
                expect={"expected_bytes": 10000},
            ),
        )
    ])
    _output, conversation, _prefix = session_runner(
        "inspect remote directory\n/exit\n", model, tool_client=tools
    )
    result = next(
        item["output"]
        for item in json.loads(conversation)
        if item.get("type") == "function_call_output"
        and item["call_id"] == "remote"
    )
    assert json.loads(result)["directory"] == cwd


class LocalDirectoryFilter:
    def __init__(self, root):
        self._root = root

    def apply(self, output, _name, _text, _cancel, *, cwd=None):
        return ToolResult.from_details({
            "local_directory": str(resolve_cwd(self._root, cwd)),
            "remote_result": output.details,
        })


def test_native_remote_directory_does_not_become_local_filter_root(tmp_path):
    remote = McpCallTool(ResponseService(NativeDirectoryService()))
    builtin = ToolClient(
        make_builtin_server(
            tmp_path, UndoManager(tmp_path / "undo"), extra_tools=(remote,)
        )
    )
    client = CombinedToolClient(
        builtin,
        directory=tmp_path,
        result_filter=LocalDirectoryFilter(tmp_path),
    )
    output = run_tool(
        client,
        "mcp_call",
        mcp_arguments(
            "remote",
            "directory",
            "revision",
            {"cwd": "/remote-only/worktree"},
            json_query_filter=".",
            expect={"expected_bytes": 10000},
        ),
    )
    result = output.details
    assert result["local_directory"] == str(tmp_path)
    assert result["remote_result"]["directory"] == "/remote-only/worktree"
