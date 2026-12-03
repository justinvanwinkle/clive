import json
import sys
from pathlib import Path

import pytest

from clive.constants import RIPGREP_FILTER_FIELD
from clive.editing.undo import UndoManager
from clive.modes.base_text import BaseTextMode
from clive.output_artifacts import new_output_path
from clive.output_artifacts import read_output_metadata
from clive.output_artifacts import record_output
from clive.output_artifacts import write_output
from clive.providers.http import Cancellation
from clive.session.rendering import display_xml
from clive.tool_expectation import evaluate_result
from clive.tools.json_query import JsonQueryExecutor
from clive.tools.result import ToolResult
from clive.tools.result_filter import ToolResultFilter
from clive.tools.server import RunTool
from clive.tools.server import ToolClient
from clive.tools.tool import output_artifact_result
from clive.tools.tool import prepare_tool_result
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool


def reader(root):
    return BaseTextMode(
        root, UndoManager(root / "undo"), root, (), max_read_bytes=10000
    )


def result_filter(root, program):
    def command():
        return [sys.executable, "-c", program]

    return ToolResultFilter(
        root,
        root,
        json_query_command=command,
        json_query_timeout_seconds=2,
        max_json_query_output_bytes=10000,
        ripgrep_command=command,
        ripgrep_timeout_seconds=2,
        max_ripgrep_output_bytes=10000,
    )


def query(root, program):
    return JsonQueryExecutor(
        root, root, lambda: [sys.executable, "-c", program], timeout_seconds=2
    )


def test_filtered_structured_artifacts_read_as_text(tmp_path):
    program = (
        "import pathlib,sys; "
        "sys.stdout.buffer.write(pathlib.Path(sys.argv[-1]).read_bytes())"
    )
    result = json.loads(
        result_filter(tmp_path, program)
        .apply(
            ToolResult('{"marker":"structured-value"}'),
            RIPGREP_FILTER_FIELD,
            "marker",
            Cancellation(),
        )
        .text
    )
    for field in ("raw_output_path", "output_path"):
        path = Path(result[field])
        assert read_output_metadata(path)["output_kind"] == "text"
        read = reader(tmp_path).read(field, str(path))
        assert "structured-value" in read["content"]
        assert "raw_output_paths" not in read


@pytest.mark.parametrize("declared", [False, True])
def test_filter_reuses_native_artifact_without_changing_its_kind(
    tmp_path, declared
):
    data = b"native\xff\x1b[31mred\x1b[0m\n"
    if declared:
        artifact = record_output(tmp_path, data, kind="terminal")
        source = Path(artifact["output_path"])
    else:
        source = new_output_path(tmp_path)
        source.write_bytes(data)
    before = read_output_metadata(source)
    program = (
        "import pathlib,sys; "
        "sys.stdout.buffer.write(pathlib.Path(sys.argv[-1]).read_bytes())"
    )
    result = json.loads(
        result_filter(tmp_path, program)
        .apply(
            output_artifact_result(
                ToolResult.from_details({
                    "status": "ok",
                    "output_path": str(source),
                }),
                native=True,
            ),
            RIPGREP_FILTER_FIELD,
            "native",
            Cancellation(),
        )
        .text
    )

    assert result["raw_output_path"] == str(source)
    assert read_output_metadata(source) == before
    assert source.read_bytes() == data
    native = reader(tmp_path).read("native", str(source))
    if declared:
        assert Path(native["raw_output_paths"][0]).read_bytes() == data
    else:
        assert native["output_kind"] == "unknown"
        assert "raw_output_paths" not in native
    filtered = reader(tmp_path).read("filtered", result["output_path"])
    assert filtered["output_kind"] == "binary"
    assert "raw_output_paths" not in filtered


def test_filtered_run_displays_native_bytes_but_not_filtered_json(
    tmp_path, capfdbinary
):
    native = b"\x1b[31moriginal\xff\x1b[0m\n"
    source = new_output_path(tmp_path)
    write_output(source, native, kind="terminal")
    filtered = result_filter(
        tmp_path, 'print(\'{"marker":"private-filter-result"}\')'
    ).apply(
        output_artifact_result(
            ToolResult.from_details({
                "status": "ok",
                "output_path": str(source),
            }),
            native=True,
        ),
        RIPGREP_FILTER_FIELD,
        "marker",
        Cancellation(),
    )
    presentation, _model = prepare_tool_result(
        RunTool(None), {RIPGREP_FILTER_FIELD: "marker"}, filtered, compact=True
    )

    display_xml(
        presentation.render(),
        color=True,
        pygments_style=None,
        base_directory=tmp_path,
    )

    shown = capfdbinary.readouterr().out
    assert native in shown
    assert b"private-filter-result" not in shown
    assert b"Content file:" in shown


def test_rejected_structured_result_artifact_reads_as_text(tmp_path):
    result = json.loads(
        evaluate_result(
            {"expected_time": 0},
            ToolResult('{"marker":"rejected-value"}'),
            tmp_path,
            elapsed_seconds=1,
            deadline_expired=True,
        ).text
    )["rejected_tool_result"]
    path = tmp_path / result["output_file"]
    assert read_output_metadata(path)["output_kind"] == "text"
    read = reader(tmp_path).read("rejected", str(path))
    assert "rejected-value" in read["content"]
    assert "raw_output_paths" not in read


@pytest.mark.parametrize("binary", [False, True])
def test_json_query_artifact_never_reads_as_terminal(tmp_path, binary):
    program = (
        "import sys; sys.stdout.buffer.write("
        + ("b'\\xff'" if binary else "b'{\\\"value\\\":1}\\n'")
        + ")"
    )
    result = query(tmp_path, program).execute(".", "input.json", Cancellation())
    path = Path(result["output_path"])
    assert read_output_metadata(path)["output_kind"] == (
        "binary" if binary else "text"
    )
    read = reader(tmp_path).read("query", str(path))
    assert "raw_output_paths" not in read
    if binary:
        assert read["output_kind"] == "binary"
    else:
        assert '"value"' in read["content"]


def test_output_metadata_sidecar_reads_as_text(tmp_path):
    artifact = record_output(tmp_path, b"content", kind="text")
    path = Path(artifact["output_path"])
    sidecar = path.with_name(f".{path.name}.metadata.json")

    assert read_output_metadata(sidecar)["output_kind"] == "text"
    read = reader(tmp_path).read("metadata", str(sidecar))
    assert '"output_kind"' in read["content"]
    assert "raw_output_paths" not in read


def test_declared_native_artifact_with_sidecar_name_keeps_its_kind(tmp_path):
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    path = directory / ".native.metadata.json"
    path.touch()
    data = b"\xff\x1b[31mnative\x1b[0m"
    write_output(path, data, kind="terminal")

    assert read_output_metadata(path)["output_kind"] == "terminal"
    result = reader(tmp_path).read("native", str(path))
    assert Path(result["raw_output_paths"][0]).read_bytes() == data


def test_fs_reads_structured_artifacts_without_terminal_replay(tmp_path):
    program = (
        "import pathlib,sys; "
        "sys.stdout.buffer.write(pathlib.Path(sys.argv[-1]).read_bytes())"
    )
    filtered = json.loads(
        result_filter(tmp_path, program)
        .apply(
            ToolResult('{"marker":"structured-value"}'),
            RIPGREP_FILTER_FIELD,
            "marker",
            Cancellation(),
        )
        .text
    )
    rejection = json.loads(
        evaluate_result(
            {"expected_time": 0},
            ToolResult('{"marker":"rejected-value"}'),
            tmp_path,
            elapsed_seconds=1,
            deadline_expired=True,
        ).text
    )["rejected_tool_result"]
    queried = query(tmp_path, 'print(\'{"marker":"query-value"}\')')
    query_path = queried.execute(".", "input.json", Cancellation())[
        "output_path"
    ]
    source = Path(filtered["raw_output_path"])
    paths = [
        source,
        Path(filtered["output_path"]),
        tmp_path / rejection["output_file"],
        Path(query_path),
        source.with_name(f".{source.name}.metadata.json"),
    ]
    arguments = {
        "ops": [
            {"key": f"read-{index}", "op": "read", "path": str(path)}
            for index, path in enumerate(paths)
        ],
        "expect": {"expected_bytes": 10000},
    }
    client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )
    output = run_tool(client, "fs", arguments)
    compact, model = prepare_tool_result(
        client.find_tool("fs"), arguments, output, compact=True
    )

    assert "structured-value" in model
    assert "rejected-value" in model
    assert "query-value" in model
    assert "structured-value" not in compact.render()
    assert "rejected-value" not in compact.render()
    assert "query-value" not in compact.render()
    assert "<command-output" not in compact.render()
