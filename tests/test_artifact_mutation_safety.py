from pathlib import Path

from clive.editing.undo import UndoManager
from clive.output_artifacts import record_output
from clive.session.rendering import command_output_reference
from clive.session.rendering import display_xml
from clive.tools.server import ToolClient
from clive.tools.tool import prepare_tool_result
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool


def test_fs_edit_invalidates_terminal_provenance_before_replay(
    tmp_path, capfdbinary
):
    artifact = record_output(tmp_path, b"native output\n", kind="terminal")
    path = Path(artifact["output_path"])
    client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )
    payload = '{"status":"private-tool-result"}'
    patch = (
        "*** Begin Patch\n"
        f"*** Update File: {path}\n"
        "@@\n-native output\n"
        f"+{payload}\n"
        "*** End Patch"
    )
    arguments = {
        "ops": [{"key": "edit", "op": "patch", "document": patch}],
        "expect": {"expected_bytes": 10000},
    }

    run_tool(client, "fs", arguments)
    assert path.read_text() == payload + "\n"
    display_xml(
        command_output_reference(path),
        color=True,
        pygments_style=None,
        base_directory=tmp_path,
    )

    shown = capfdbinary.readouterr().out
    assert b"private-tool-result" not in shown
    assert path.read_text() == payload + "\n"

    read_arguments = {
        "ops": [{"key": "read", "op": "read", "path": str(path)}],
        "expect": {"expected_bytes": 10000},
    }
    output = run_tool(client, "fs", read_arguments)
    compact, model = prepare_tool_result(
        client.find_tool("fs"), read_arguments, output, compact=True
    )
    assert payload in model
    assert "private-tool-result" not in compact.render()
