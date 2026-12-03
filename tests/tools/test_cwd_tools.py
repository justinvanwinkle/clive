import io
import json
import sys
import threading
from pathlib import Path
from queue import Queue

import pytest

from clive.editing.undo import UndoManager
from clive.providers.http import Cancellation
from clive.tools.catalog import ToolCatalog
from clive.tools.clipboard import CopyTool
from clive.tools.json_query import JsonQueryExecutor
from clive.tools.mcp import CombinedToolClient
from clive.tools.mcp_service import McpCallTool
from clive.tools.result import ToolResult
from clive.tools.ripgrep import RipgrepExecutor
from clive.tools.server import ToolClient
from clive.tools.shell import run_shell_command
from tests.mcp_support import mcp_arguments
from tests.mcp_support import ResponseService
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool
from tests.tool_server import TestToolClient


def client(root):
    return ToolClient(
        make_builtin_server(root, UndoManager(root / "undo"), root / "session")
    )


def invoke(tools, name, arguments):
    return run_tool(
        tools,
        name,
        {
            **arguments,
            "key": arguments.get("key", name),
            "expect": {"expected_bytes": 10000, "expected_time": 5},
        },
    )


def test_all_builtin_schemas_accept_cwd_and_fs_uses_override(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (tmp_path / "value.txt").write_text("base-only")
    (other / "value.txt").write_text("override-only")
    tools = client(tmp_path)
    for definition in tools.responses_tools():
        assert definition["parameters"]["properties"]["cwd"]["type"] == "string"
    result = invoke(
        tools,
        "fs",
        {
            "cwd": str(other),
            "ops": [
                {"key": "read-override", "op": "read", "path": "value.txt"}
            ],
        },
    )
    assert "override-only" in result.text
    assert "base-only" not in result.text


def test_fs_keeps_call_directories_independent_between_threads(tmp_path):
    tools = client(tmp_path)
    start = threading.Barrier(3)
    results = Queue()
    previous = Path.cwd()
    for name in ("left", "right"):
        directory = tmp_path / name
        directory.mkdir()
        (directory / "value.txt").write_text(f"{name}-content")

    def read(name):
        start.wait(timeout=5)
        result = invoke(
            tools,
            "fs",
            {
                "cwd": str(tmp_path / name),
                "ops": [{"key": name, "op": "read", "path": "value.txt"}],
            },
        )
        results.put((name, result.text))

    threads = [
        threading.Thread(target=read, args=(name,))
        for name in ("left", "right")
    ]
    for thread in threads:
        thread.start()
    start.wait(timeout=5)
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    for _ in threads:
        name, output = results.get(timeout=1)
        assert f"{name}-content" in output
    assert Path.cwd() == previous


def test_fs_patch_and_undo_share_owners_without_changing_default_root(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (tmp_path / "value.txt").write_text("base\n")
    (other / "value.txt").write_text("old\n")
    tools = client(tmp_path)
    invoke(
        tools,
        "fs",
        {
            "cwd": str(other),
            "ops": [
                {
                    "key": "edit",
                    "op": "patch",
                    "document": (
                        "*** Begin Patch\n*** Update File: value.txt\n"
                        "@@\n-old\n+new\n"
                        "*** End Patch"
                    ),
                }
            ],
        },
    )
    assert (other / "value.txt").read_text() == "new\n"
    invoke(
        tools, "fs", {"ops": [{"key": "restore", "op": "undo", "of": "edit"}]}
    )
    assert (other / "value.txt").read_text() == "old\n"
    assert (tmp_path / "value.txt").read_text() == "base\n"


def test_run_reports_actual_absolute_directory_and_preserves_raw_output(
    tmp_path,
):
    other = tmp_path / "other"
    other.mkdir()
    output = invoke(
        client(tmp_path), "run", {"cwd": "other", "command": ["pwd"]}
    )
    result = json.loads(output.text)
    assert result["status"] == "ok"
    assert result["cwd"] == str(other)
    assert (
        Path(result["output_path"]).read_bytes() == str(other).encode() + b"\n"
    )


def test_ripgrep_and_glob_use_their_call_directory(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (tmp_path / "base.txt").write_text("only-base")
    (other / "other.txt").write_text("only-other")
    search = RipgrepExecutor(
        tmp_path, lambda: ["rg"], timeout_seconds=5, max_output_bytes=10000
    )
    result = search.search("only-other", Cancellation(), cwd="other")
    assert result["status"] == "ok"
    assert result["cwd"] == str(other)
    assert result["matches"][0]["path"] == "other.txt"
    assert search.glob("*.txt", Cancellation(), cwd="other")["paths"] == [
        "other.txt"
    ]


def test_json_query_process_opens_relative_input_in_call_directory(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "input.json").write_text('{"origin":"other"}')
    # This process probe checks executor cwd, not the external query language.
    command = [
        sys.executable,
        "-c",
        ("import json,sys; print(json.dumps(json.load(open(sys.argv[-1]))))"),
    ]
    query = JsonQueryExecutor(
        tmp_path, tmp_path / "session", lambda: command, timeout_seconds=5
    )
    result = query.execute(".", "input.json", Cancellation(), cwd="other")
    assert result["status"] == "ok"
    assert result["cwd"] == str(other)
    assert json.loads(Path(result["output_path"]).read_text()) == {
        "origin": "other"
    }


class EchoConnection:
    def call(self, name, arguments, cancel=None):
        text = json.dumps({"name": name, "arguments": arguments})
        return {"content": [{"type": "text", "text": text}], "isError": False}


@pytest.mark.parametrize("native_cwd", [False, True])
def test_remote_tools_strip_only_clive_owned_cwd(native_cwd, tmp_path):
    tool = McpCallTool(ResponseService(EchoConnection()))
    tools = CombinedToolClient(ToolCatalog([tool]))
    payload = {"cwd": "/remote/folder"} if native_cwd else {}
    fields = mcp_arguments(
        "remote", "operation", "revision", payload, cwd=str(tmp_path)
    )
    result = json.loads(invoke(tools, "mcp_call", fields).text)
    assert result["arguments"] == payload
    rendered = tool.render_invocation({"cwd": str(tmp_path)})
    assert "cwd=" in rendered


@pytest.mark.parametrize("path_object", [False, True])
def test_user_shell_command_uses_explicit_cwd(tmp_path, path_object):
    output = bytearray()
    _, artifact, _, _ = run_shell_command(
        "pwd",
        io.StringIO(),
        tmp_path / "session",
        cancel=Cancellation(),
        max_output_bytes=10000,
        emit=output.extend,
        cwd=tmp_path if path_object else str(tmp_path),
    )
    assert bytes(output) == str(tmp_path).encode() + b"\n"
    assert artifact.read_bytes() == bytes(output)


class MemoryClipboard:
    def __init__(self):
        self.contents = None

    def copy(self, data, mime):
        self.contents = data, mime
        return "memory"


def test_copy_relative_file_uses_call_directory(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (tmp_path / "value.txt").write_text("base-only")
    (other / "value.txt").write_text("override-only")
    clipboard = MemoryClipboard()
    result = CopyTool(
        clipboard, other, max_bytes=1000, path="value.txt"
    ).execute(Cancellation())
    assert not result.failed
    assert clipboard.contents == (b"override-only", "text/plain")


class SchemaRoutedClient(TestToolClient):
    def __init__(self, native_cwd):
        self._native_cwd = native_cwd

    def entries(self):
        definition = {"name": "remote", "description": "Remote operation"}
        if self._native_cwd:
            definition["parameters"] = {
                "type": "object",
                "properties": {"cwd": {"type": "string"}},
            }
        return [self.entry(definition)]

    def invoke(self, name, fields, inputs, cancel, output_path):
        return ToolResult.from_details({"cwd": inputs.cwd, "arguments": fields})


@pytest.mark.parametrize("native_cwd", [False, True])
def test_combined_client_leaves_cwd_to_the_tool(native_cwd, tmp_path):
    tools = CombinedToolClient(SchemaRoutedClient(native_cwd))
    result = json.loads(invoke(tools, "remote", {"cwd": str(tmp_path)}).text)
    assert result["cwd"] == str(tmp_path)
    assert result["arguments"] == {}
