import json

import pytest

from clive.editing.undo import UndoManager
from clive.output_artifacts import read_output_metadata
from clive.output_artifacts import write_output
from clive.providers.http import Cancellation
from clive.session.rendering import display_xml
from clive.tool_expectation import evaluate_result
from clive.tools.result import ToolResult
from clive.tools.server import CommandOutputRegistry
from clive.tools.server import ReadCommandOutputTool
from clive.tools.server import ToolClient
from clive.tools.tool import prepare_tool_result
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool


def owned_output(details, path):
    return ToolResult.from_details(details)._replace(artifact_path=str(path))


@pytest.mark.parametrize("data", [b'{"payload":"private"}', b"\xff\x1b[31m"])
def test_expectation_preserves_unknown_output_by_reference(tmp_path, data):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    path = directory / "legacy.log"
    path.write_bytes(data)
    supplied = {
        "status": "ok",
        "output_path": str(path),
        "output": "existing model content",
    }
    supplied = owned_output(supplied, path)

    result = json.loads(
        evaluate_result(
            {"expected_bytes": 1000},
            supplied,
            tmp_path,
            elapsed_seconds=0.1,
            deadline_expired=False,
        ).text
    )

    assert result["output_kind"] == "unknown"
    assert result["output_display"] == "reference"
    assert result["output_path"] == str(path)
    assert result["output"] == "existing model content"
    assert path.read_bytes() == data
    assert not path.with_name(f".{path.name}.metadata.json").exists()


def test_expectation_exposes_readable_unknown_output_to_model(tmp_path):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    path = directory / "legacy.log"
    text = '{"payload":"private"}\n'
    path.write_text(text)

    result = json.loads(
        evaluate_result(
            {"expected_bytes": 1000},
            owned_output({"status": "ok", "output_path": str(path)}, path),
            tmp_path,
            elapsed_seconds=0.1,
            deadline_expired=False,
        ).text
    )

    assert result["output"] == text
    assert result["output_display"] == "reference"
    assert result["output_kind"] == "unknown"


def test_unknown_invalid_utf8_remains_available_by_reference(tmp_path):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    path = directory / "legacy.log"
    path.write_bytes(b"\xff\x1b[31m")

    result = json.loads(
        evaluate_result(
            {"expected_bytes": 1000},
            owned_output({"status": "ok", "output_path": str(path)}, path),
            tmp_path,
            elapsed_seconds=0.1,
            deadline_expired=False,
        ).text
    )

    assert result["output_path"] == str(path)
    assert result["output_display"] == "reference"
    assert "output" not in result
    assert "artifact" in result["hint"]
    assert path.read_bytes() == b"\xff\x1b[31m"


def test_unknown_model_output_honors_existing_truncation_limit(tmp_path):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    path = directory / "legacy.log"
    path.write_text("abcdef")

    result = json.loads(
        evaluate_result(
            {"expected_bytes": 1000},
            owned_output(
                {
                    "status": "ok",
                    "output_path": str(path),
                    "max_output_bytes": 3,
                },
                path,
            ),
            tmp_path,
            elapsed_seconds=0.1,
            deadline_expired=False,
        ).text
    )

    assert result["output"].startswith("abc")
    assert "def" not in result["output"]
    assert result["truncated"] is True
    assert result["output_display"] == "reference"
    assert path.read_text() == "abcdef"


def test_untyped_run_alias_replacement_does_not_become_terminal(
    tmp_path, capfdbinary
):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    path = directory / "legacy.log"
    path.write_bytes(b"previous command output")
    aliases = CommandOutputRegistry(tmp_path)
    assert aliases.record("old-run", path)
    data = b'{"payload":"private-json"}'
    path.write_bytes(data)
    tool = ReadCommandOutputTool(aliases, alias="old-run")

    arguments = {"alias": "old-run"}
    result = tool.execute(Cancellation())
    presentation, model = prepare_tool_result(
        tool, arguments, result, compact=True
    )
    display_xml(
        presentation.render(),
        color=True,
        pygments_style=None,
        base_directory=tmp_path,
    )

    assert b"private-json" not in capfdbinary.readouterr().out
    assert json.loads(model)["output_display"] == "reference"
    assert read_output_metadata(path)["output_kind"] == "unknown"
    assert not path.with_name(f".{path.name}.metadata.json").exists()
    assert path.read_bytes() == data


def test_declared_terminal_run_alias_replays_exact_native_bytes(
    tmp_path, capfdbinary
):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    path = directory / "run.log"
    path.touch()
    data = b'\x1b[31m{"native":true}\xff\x1b[0m\n'
    write_output(path, data, kind="terminal")
    aliases = CommandOutputRegistry(tmp_path)
    assert aliases.record("run", path)
    tool = ReadCommandOutputTool(aliases, alias="run")

    arguments = {"alias": "run"}
    result = tool.execute(Cancellation())
    presentation, model = prepare_tool_result(
        tool, arguments, result, compact=True
    )
    display_xml(
        presentation.render(),
        color=True,
        pygments_style=None,
        base_directory=tmp_path,
    )

    assert data in capfdbinary.readouterr().out
    assert json.loads(model)["output_path"] == str(path)
    assert read_output_metadata(path)["output_kind"] == "terminal"
    assert path.read_bytes() == data


@pytest.mark.parametrize("inside", [False, True])
def test_run_alias_rejects_symlink_replacement(tmp_path, inside):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    path = directory / "legacy.log"
    path.touch()
    aliases = CommandOutputRegistry(tmp_path)
    assert aliases.record("old-run", path)
    target = (directory if inside else tmp_path) / "other.log"
    target.write_text('{"payload":"private"}')
    path.unlink()
    path.symlink_to(target)

    result = (
        ReadCommandOutputTool(aliases, alias="old-run")
        .execute(Cancellation())
        .details
    )

    assert result["status"] == "error"
    assert "output" in result["reason"]
    assert target.read_text() == '{"payload":"private"}'
    assert not target.with_name(f".{target.name}.metadata.json").exists()


@pytest.mark.parametrize("kind", ["text", "binary"])
def test_run_alias_does_not_reclassify_declared_nonterminal_output(
    tmp_path, kind
):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    path = directory / "declared.log"
    path.touch()
    write_output(path, b"content", kind=kind)
    aliases = CommandOutputRegistry(tmp_path)
    assert aliases.record("old-run", path)

    result = (
        ReadCommandOutputTool(aliases, alias="old-run")
        .execute(Cancellation())
        .details
    )

    assert result["output_kind"] == kind
    assert result["output_display"] == "reference"
    assert read_output_metadata(path)["output_kind"] == kind
    assert path.read_bytes() == b"content"


@pytest.mark.parametrize(
    "selection", ["exact", "head", "range", "glob", "failed-batch"]
)
def test_fs_unknown_result_is_summary_only_but_model_keeps_text(
    tmp_path, capfdbinary, selection
):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    path = directory / "legacy.log"
    path.write_text('{"payload":"private-json"}\n')
    client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )
    read = {"key": "read", "op": "read", "path": str(path)}
    if selection == "head":
        read["head"] = 1
    elif selection == "range":
        read.update({"start_line": 1, "end_line": 1})
    elif selection == "glob":
        read["path"] = str(directory / "*.log")
    operations = [read]
    if selection == "failed-batch":
        operations.append({
            "key": "missing",
            "op": "read",
            "path": "missing.txt",
        })
    arguments = {"ops": operations, "expect": {"expected_bytes": 1000}}
    output = run_tool(client, "fs", arguments)
    presentation, model = prepare_tool_result(
        client.find_tool("fs"), arguments, output, compact=True
    )

    display_xml(
        presentation.render(),
        color=True,
        pygments_style=None,
        base_directory=tmp_path,
    )

    assert b"private-json" not in capfdbinary.readouterr().out
    assert "private-json" in model
    assert not path.with_name(f".{path.name}.metadata.json").exists()


def test_fs_unknown_binary_reports_reference_without_terminal_replay(tmp_path):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    path = directory / "legacy.log"
    path.write_bytes(b"\xff\x1b[31m")
    client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )
    arguments = {
        "ops": [{"key": "read", "op": "read", "path": str(path)}],
        "expect": {"expected_bytes": 1000},
    }

    output = run_tool(client, "fs", arguments)
    compact, model = prepare_tool_result(
        client.find_tool("fs"), arguments, output, compact=True
    )

    assert "unknown" in compact.render()
    assert "hint" in compact.render()
    assert str(path) in compact.render()
    assert "<command-output " not in compact.render()
    assert "unknown" in model
    assert path.read_bytes() == b"\xff\x1b[31m"


def test_fs_glob_displays_native_bytes_without_unknown_structured_data(
    tmp_path, capfdbinary
):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    unknown = directory / "unknown.log"
    unknown.write_text('{"payload":"private-json"}\n')
    native = directory / "native.log"
    native_bytes = b"\x1b[32mnative\xff\x1b[0m\n"
    write_output(native, native_bytes, kind="terminal")
    client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )
    arguments = {
        "ops": [
            {"key": "read", "op": "read", "path": str(directory / "*.log")}
        ],
        "expect": {"expected_bytes": 1000},
    }

    output = run_tool(client, "fs", arguments)
    compact, model = prepare_tool_result(
        client.find_tool("fs"), arguments, output, compact=True
    )
    display_xml(
        compact.render(),
        color=True,
        pygments_style=None,
        base_directory=tmp_path,
    )

    shown = capfdbinary.readouterr().out
    assert native_bytes in shown
    assert b"private-json" not in shown
    assert "private-json" in model
    assert "native" in model
