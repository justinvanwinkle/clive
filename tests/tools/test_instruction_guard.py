from concurrent.futures import ThreadPoolExecutor

import pytest

from clive.editing.undo import UndoManager
from clive.session.subagents import SubagentTools
from clive.tools.mcp import CombinedToolClient
from clive.tools.server import ToolClient
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool


class RulesGuard:
    def __init__(self, source, expected):
        self._source = source
        self._expected = expected

    def check(self, directories):
        if self._source.parent not in directories:
            return None
        current = self._source.read_text() if self._source.exists() else None
        if current != self._expected:
            return "Instructions changed; operation not executed."
        return None


def add(key, path, content):
    return {
        "key": key,
        "op": "patch",
        "document": (
            f"*** Begin Patch\n*** Add File: {path}\n+{content}\n*** End Patch"
        ),
    }


def routed_client(server, route):
    direct = ToolClient(server)
    if route == "direct":
        return direct
    client = CombinedToolClient(direct, directory=direct.directory)
    if route == "snapshot":
        return client.snapshot()
    if route == "child":
        return SubagentTools(client, "workspace")
    return client


@pytest.mark.parametrize("route", ["direct", "combined", "snapshot", "child"])
def test_changed_rules_stop_batch_without_consuming_pending_key(
    tmp_path, route
):
    source = tmp_path / "pkg" / "AGENTS.md"
    server = make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    client = routed_client(server, route)
    operations = [
        add("rules", "pkg/AGENTS.md", "Review changes."),
        add("target", "pkg/file.py", "pass"),
    ]
    arguments = {"ops": operations, "expect": {"expected_bytes": 10000}}
    result = run_tool(
        client, "fs", arguments, instruction_guard=RulesGuard(source, None)
    )
    assert source.read_text() == "Review changes.\n"
    assert not (tmp_path / "pkg" / "file.py").exists()
    assert "instructions_changed" in result.text
    retry = run_tool(
        client,
        "fs",
        {"ops": operations[1:], "expect": {"expected_bytes": 10000}},
        instruction_guard=RulesGuard(source, "Review changes.\n"),
    )
    assert "duplicate key" not in retry.text
    assert (tmp_path / "pkg" / "file.py").read_text() == "pass\n"


def test_guard_is_preserved_when_filter_is_requested(tmp_path):
    source = tmp_path / "AGENTS.md"
    source.write_text("New rules.")
    client = CombinedToolClient(
        ToolClient(
            make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
        ),
        directory=tmp_path,
    )
    result = run_tool(
        client,
        "fs",
        {
            "ops": [add("target", "file.py", "pass")],
            "expect": {"expected_bytes": 10000},
            "ripgrep_filter": "pass",
        },
        instruction_guard=RulesGuard(source, "Old rules."),
    )
    assert "instructions_changed" in result.text
    assert not (tmp_path / "file.py").exists()


def test_background_execution_checks_the_captured_guard(tmp_path):
    source = tmp_path / "AGENTS.md"
    guard = RulesGuard(source, None)
    client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )
    source.write_text("New rules since request generation.")
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            run_tool,
            client,
            "fs",
            {
                "ops": [add("background", "file.py", "pass")],
                "expect": {"expected_bytes": 10000},
            },
            output_path=tmp_path / "output.log",
            instruction_guard=guard,
        )
        result = future.result(timeout=5)
    assert "instructions_changed" in result.text
    assert not (tmp_path / "file.py").exists()
