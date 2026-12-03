import json
import sys
import threading
from pathlib import Path

import pytest

from clive.editing.undo import UndoManager
from clive.modes.python import PythonMode
from clive.output_artifacts import write_output
from clive.providers.http import Cancellation
from clive.read_context import ReadContext
from clive.session.rendering import display_xml
from clive.tool_expectation import evaluate_result
from clive.tools.arguments import decode_tool_arguments
from clive.tools.arguments import split_tool_input
from clive.tools.result import ToolResult
from clive.tools.server import _fs_markdown
from clive.tools.server import FilesystemTool
from clive.tools.server import JsonQueryTool
from clive.tools.server import ReadCommandOutputTool
from clive.tools.server import ReadScreenTool
from clive.tools.server import RipgrepTool
from clive.tools.server import RunTool
from clive.tools.server import ToolClient
from clive.tools.server import TtyInfoTool
from clive.tools.tool import AICallableTool
from clive.tools.tool import ToolDefinition
from clive.worker_thread import Shutdown
from tests.modes.fake_lsp_server import fake_lsp_command
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool as invoke_tool


def make_python_mode(root, command):
    return PythonMode(
        root,
        command,
        shutdown=Shutdown(),
        reader_shutdown_timeout_seconds=1,
        request_timeout_seconds=60,
    )


def builtin_client(root, *, output_directory=None, **options):
    undo_manager = UndoManager(root / "session" / "undo")
    server = make_builtin_server(
        root, undo_manager, output_directory, **options
    )
    return ToolClient(server)


@pytest.fixture
def workspace(tmp_path):
    undo_manager = UndoManager(tmp_path / "session" / "undo")
    server = make_builtin_server(tmp_path, undo_manager)
    return tmp_path, server, ToolClient(server)


@pytest.fixture
def command_outputs(tmp_path):
    session = tmp_path / "session"
    directory = session / "command_outputs"
    directory.mkdir(parents=True)
    return directory, builtin_client(tmp_path, output_directory=session)


@pytest.fixture
def unavailable_python_workspace(tmp_path):
    mode = make_python_mode(tmp_path, ["clive-no-such-binary"])
    return tmp_path, builtin_client(tmp_path, modes=(mode,))


def run_ops(client, *ops, read_context=None):
    result = invoke_tool(
        client,
        "fs",
        {"ops": list(ops), "expect": {"expected_lines": 1000}},
        read_context=read_context,
    )
    assert result.details is not None
    return result.details["results"]


def call_ops(client, *ops):
    arguments = {"ops": list(ops), "expect": {"expected_lines": 1000}}
    output = invoke_tool(client, "fs", arguments)
    return client.find_tool("fs").model_output(arguments, output)


def run_command(client, command, cancel=None):
    output = invoke_tool(
        client,
        "run",
        {
            "command": command,
            "expect": {"expected_bytes": 10000, "expected_time": 10},
        },
        cancel=cancel,
    )
    return json.loads(output.text)


def call_tool(client, name, arguments):
    expectation = {"expected_lines": 1000}
    if name == "run":
        expectation = {"expected_bytes": 10000, "expected_time": 10}
    arguments = {"expect": expectation, **arguments}
    return json.loads(invoke_tool(client, name, arguments).text)


def patch_document(*body_lines):
    parts = ("*** Begin Patch", *body_lines, "*** End Patch")
    return "\n".join(parts)


def test_responses_tools_lowering_is_stable(workspace):
    _, _, client = workspace

    tools = client.responses_tools()

    assert [tool["name"] for tool in tools] == [
        "fs",
        "run",
        "read_command_output",
        "json_query",
        "ripgrep",
        "read_screen",
        "tty_info",
    ]
    tool = tools[0]
    assert tool["type"] == "function"
    assert tool["name"] == "fs"
    assert tool["strict"] is False
    assert tool["parameters"]["required"] == ["ops", "expect", "key"]
    op_properties = tool["parameters"]["properties"]["ops"]["items"][
        "properties"
    ]
    assert "echo" not in op_properties
    assert tool["description"].startswith(
        "The read operation is file-only; directories are rejected.\n"
    )
    assert "only operations" in tool["description"]
    assert "no parallel operation" in tool["description"]
    assert "unique across the whole session" in tool["description"]
    assert all("Example" in candidate["description"] for candidate in tools)
    run_tool = next(
        candidate for candidate in tools if candidate["name"] == "run"
    )
    run_expect = run_tool["parameters"]["properties"]["expect"]
    assert run_expect["required"] == ["expected_bytes", "expected_time"]
    assert "not estimates" in run_expect["description"]
    assert tools == client.responses_tools()


def test_client_tool_definitions_are_a_snapshot_of_the_catalog(workspace):
    _, server, client = workspace
    tool = client.find_tool("fs")
    original = client.responses_tools()[0]["parameters"]["required"][:]

    tool.input_schema["required"].append("later")

    assert client.responses_tools()[0]["parameters"]["required"] == original
    fresh = ToolClient(server)
    assert fresh.responses_tools()[0]["parameters"]["required"] == [
        *original,
        "later",
    ]
    client.responses_tools()[0]["parameters"]["required"].append("local")
    assert tool.input_schema["required"] == [*original, "later"]


@pytest.mark.parametrize("arguments", ["[]", "null", '"text"'])
def test_tool_argument_decoder_rejects_non_object_arguments(arguments):
    with pytest.raises(ValueError, match="arguments must be a JSON object"):
        decode_tool_arguments(arguments)


def test_builtin_client_reports_unknown_tools(workspace):
    _, _, client = workspace

    assert json.loads(invoke_tool(client, "missing", {}).text) == {
        "error": "unknown tool 'missing'"
    }


def test_local_dispatch_isolates_arguments_and_tool_owned_results(tmp_path):
    class MutatingTool(AICallableTool):
        def __init__(self, supplied: list[str] | None = None):
            super().__init__("mutate", "Mutate an owned value.", {})
            self.values = ["original"]
            self.supplied = [] if supplied is None else supplied

        def from_dict(self, fields, inputs):
            return MutatingTool(list(fields["values"]))

        def execute(self, cancel=None, output_path=None):
            self.supplied.append("changed")
            return ToolResult.from_details({"values": list(self.values)})

    tool = MutatingTool()
    server = make_builtin_server(
        tmp_path, UndoManager(tmp_path / "undo"), extra_tools=[tool]
    )
    client = ToolClient(server)
    arguments = {"values": [], "expect": {"expected_lines": 10}}

    result = invoke_tool(client, "mutate", arguments)
    assert result.details is not None
    result.details["values"].append("caller")

    assert arguments["values"] == []
    assert tool.values == ["original"]


@pytest.mark.parametrize(
    "expectation",
    [{"expected_bytes": 1000}, {"expected_time": 10}, {"expected_lines": 10}],
)
def test_run_requires_output_and_time_limits(workspace, expectation):
    _, _, client = workspace
    with pytest.raises(ValueError) as rejected:
        client.find_entry("run").validate_input(
            split_tool_input(client.directory, expect=expectation)[1]
        )

    assert str(rejected.value) == (
        "run expect is required and must set both expected_bytes and "
        "expected_time"
    )


def test_run_accepts_output_and_time_limits(workspace):
    _, _, client = workspace
    client.find_entry("run").validate_input(
        split_tool_input(
            client.directory,
            expect={"expected_bytes": 1000, "expected_time": 5},
        )[1]
    )


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("fs", {"ops": []}),
        ("run", {"command": ["true"]}),
        ("read_command_output", {"alias": "tests"}),
        ("json_query", {"filter": ".", "path": "input.json"}),
        ("ripgrep", {"pattern": "x"}),
        ("read_screen", {}),
        ("tty_info", {}),
    ],
)
def test_gated_tools_require_a_stated_expectation(workspace, name, arguments):
    _, _, client = workspace
    with pytest.raises(ValueError, match="expect is required"):
        client.find_entry(name).validate_input(
            split_tool_input(client.directory, **arguments)[1]
        )


def test_every_builtin_is_a_concrete_ai_callable_tool(workspace):
    _, server, _ = workspace

    tools = server.tools
    assert [type(tool) for tool in tools] == [
        FilesystemTool,
        RunTool,
        ReadCommandOutputTool,
        JsonQueryTool,
        RipgrepTool,
        ReadScreenTool,
        TtyInfoTool,
    ]
    assert all(isinstance(tool, ToolDefinition) for tool in tools)


def test_run_tees_output_to_supplied_live_artifact(workspace, tmp_path):
    _, _, client = workspace
    output_path = tmp_path / "background-output.log"
    output_path.touch()

    result = json.loads(
        invoke_tool(
            client,
            "run",
            {
                "command": [sys.executable, "-c", "print('live output')"],
                "expect": {"expected_bytes": 1000, "expected_time": 10},
            },
            output_path=output_path,
        ).text
    )

    assert result["status"] == "ok"
    assert output_path.read_text() == "live output\n"


def test_command_output_can_be_read_by_run_alias(workspace):
    _, _, client = workspace
    command_bytes = b"first\n\x1b[31mred\x1b[0m\n"

    run_result = call_tool(
        client,
        "run",
        {
            "key": "build",
            "command": [
                sys.executable,
                "-c",
                f"import sys; sys.stdout.buffer.write({command_bytes!r})",
            ],
        },
    )
    read_result = call_tool(client, "read_command_output", {"alias": "build"})

    assert read_result["status"] == "ok"
    assert read_result["output_path"] == run_result["output_path"]
    assert Path(read_result["output_path"]).read_bytes() == command_bytes


def test_reused_alias_targets_latest_run_even_when_it_cannot_start(workspace):
    _, _, client = workspace
    first = call_tool(
        client,
        "run",
        {"key": "check", "command": [sys.executable, "-c", "print('old')"]},
    )

    failed = call_tool(
        client,
        "run",
        {"key": "check", "command": ["command-that-does-not-exist"]},
    )
    latest = call_tool(client, "read_command_output", {"alias": "check"})

    assert failed["status"] == "error"
    assert latest["status"] == "ok"
    assert latest["output_path"] != first["output_path"]
    assert Path(latest["output_path"]).read_bytes() == b""


def test_command_output_alias_survives_tool_server_restart(tmp_path):
    session_directory = tmp_path / "session"
    undo_manager = UndoManager(session_directory / "undo")
    first_client = ToolClient(
        make_builtin_server(tmp_path, undo_manager, session_directory)
    )
    run_result = call_tool(
        first_client,
        "run",
        {"key": "persisted", "command": [sys.executable, "-c", "print(42)"]},
    )

    second_client = ToolClient(
        make_builtin_server(tmp_path, undo_manager, session_directory)
    )
    read_result = call_tool(
        second_client, "read_command_output", {"alias": "persisted"}
    )

    assert read_result["output_path"] == run_result["output_path"]
    assert Path(read_result["output_path"]).read_bytes() == b"42\n"


def test_unknown_command_output_alias_reports_error(workspace):
    _, _, client = workspace

    result = call_tool(client, "read_command_output", {"alias": "not-run"})

    assert result == {
        "status": "error",
        "reason": "unknown command alias 'not-run'",
    }


def test_run_resolves_cwd_from_workspace(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "subdirectory").mkdir()

    result = call_tool(
        client,
        "run",
        {
            "command": [sys.executable, "-c", "import os; print(os.getcwd())"],
            "cwd": "subdirectory",
        },
    )

    assert result["status"] == "ok"
    assert Path(result["output_path"]).read_text().strip() == str(
        tmp_path / "subdirectory"
    )


def test_json_query_passes_filter_and_path_without_shell(tmp_path):
    (tmp_path / "input.json").write_text('{"users":[{"name":"Ada"}]}')
    script = tmp_path / "fake_jaq.py"
    script.write_text(
        "import json, sys\n"
        "value = {'filter': sys.argv[-2], "
        "'input': json.load(open(sys.argv[-1]))}\n"
        "print(json.dumps(value, separators=(',', ':')))\n"
    )
    undo_manager = UndoManager(tmp_path / "session" / "undo")
    server = make_builtin_server(
        tmp_path,
        undo_manager,
        json_query_command=lambda: [sys.executable, str(script)],
    )
    client = ToolClient(server)
    filter_text = ".users | map(.name); $(touch injected)"

    result = call_tool(
        client, "json_query", {"filter": filter_text, "path": "input.json"}
    )

    assert result["status"] == "ok"
    assert json.loads(Path(result["output_path"]).read_text()) == {
        "filter": filter_text,
        "input": {"users": [{"name": "Ada"}]},
    }
    assert not (tmp_path / "injected").exists()


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"filter": 1, "path": "input.json"},
        {"filter": "."},
        {"filter": ".", "input": {}},
        {"filter": ".", "path": 1},
    ],
)
def test_json_query_rejects_malformed_arguments(workspace, arguments):
    _, _, client = workspace

    result = json.loads(invoke_tool(client, "json_query", arguments).text)

    assert "error" in result


def test_batch_result_explicitly_reports_sequential_execution(workspace):
    _, _, client = workspace

    output = invoke_tool(
        client,
        "fs",
        {
            "ops": [{"key": "r1", "op": "read", "path": "x"}],
            "expect": {"expected_lines": 1000},
        },
    )

    assert "- **execution:** sequential" in output.text


@pytest.mark.parametrize(
    ("pattern", "maximum", "expected", "truncated"),
    [
        ("*.txt", None, ["a space.txt", 'b"quote.txt', "é.txt"], False),
        ("*.txt", 1, ["a space.txt"], True),
        ("*.txt", 3, ["a space.txt", 'b"quote.txt', "é.txt"], False),
        ("*.txt", 4, ["a space.txt", 'b"quote.txt', "é.txt"], False),
        ("*.missing", None, [], False),
    ],
)
def test_glob_model_output_preserves_paths_and_limits(
    workspace, pattern, maximum, expected, truncated
):
    root, _, client = workspace
    for name in ("é.txt", 'b"quote.txt', "a space.txt"):
        (root / name).write_text("must not read file contents")
    operation = {"key": "listing", "op": "glob", "pattern": pattern}
    if maximum is not None:
        operation["max_results"] = maximum
    arguments = {
        "key": "glob-test",
        "ops": [operation],
        "expect": {"expected_bytes": 10000},
    }

    output = invoke_tool(client, "fs", arguments)
    model = client.find_tool("fs").model_output(arguments, output)

    paths = [
        json.loads(line[4:])
        for line in model.splitlines()
        if line.startswith("  - ")
    ]
    assert paths == expected
    if expected:
        assert expected[0] in output.text
    assert f"- **truncated:** {truncated}" in model
    assert "must not read file contents" not in model
    assert "error" not in model


def test_mixed_batch_reads_command_output_into_markdown(
    tmp_path, command_outputs, capfdbinary
):
    output_directory, client = command_outputs
    output_path = output_directory / "ABC_output.log"
    command_bytes = b"\x1b[31mred\xff\x1b[0m\n"
    write_output(output_path, command_bytes, kind="terminal")
    second_output = output_directory / "DEF_output.log"
    write_output(second_output, b"\x1b[32mgreen\x1b[0m\n", kind="terminal")
    third_output = output_directory / "GHI_output.log"
    write_output(third_output, b"\x1b[34mblue\x1b[0m\n", kind="terminal")
    (tmp_path / "migration.sql").write_text("select 1;\n")
    (tmp_path / "safe.txt").write_text("ordinary result\n")
    arguments = {
        "ops": [
            {"key": "raw", "op": "read", "path": str(output_path)},
            {
                "key": "raw-two",
                "op": "read",
                "path": "command_outputs/DEF_output.log",
            },
            {
                "key": "raw-three",
                "op": "read",
                "path": "command_outputs/GHI_output.log",
            },
            {"key": "glob", "op": "glob", "pattern": "*.sql"},
            {"key": "safe", "op": "read", "path": "safe.txt"},
        ],
        "expect": {"expected_lines": 1000},
    }

    result = invoke_tool(client, "fs", arguments)
    output = result.text
    presentation = client.find_tool("fs").present(arguments, result).render()

    assert "red" in output
    assert "green" in output
    assert "blue" in output
    assert "## glob" in output
    assert "**paths:** 1 entries" in output
    assert "ordinary result" in output
    assert result.details is not None
    assert all(
        operation["status"] == "ok" and "content" in operation
        for operation in result.details["results"][:3]
    )
    display_xml(
        presentation,
        color=True,
        pygments_style=None,
        base_directory=output_directory.parent,
    )
    visible = capfdbinary.readouterr().out
    assert b"red" in visible
    assert b"green" in visible
    assert b"blue" in visible


def test_fs_reads_files_inside_command_output_directory(
    tmp_path, command_outputs
):
    output_directory, client = command_outputs
    write_output(
        output_directory / "cmd_output.log",
        b"\x1b[31mprivate terminal bytes\xff",
        kind="terminal",
    )
    results = run_ops(
        client,
        {
            "key": "read_cmd",
            "op": "read",
            "path": "command_outputs/cmd_output.log",
        },
    )

    raw_paths = results[0].pop("raw_output_paths")
    assert len(raw_paths) == 1
    assert Path(raw_paths[0]).read_bytes() == (
        b"\x1b[31mprivate terminal bytes\xff"
    )
    assert results == [
        {
            "key": "read_cmd",
            "status": "ok",
            "path": "command_outputs/cmd_output.log",
            "content": "private terminal bytes\ufffd",
            "cwd": str(tmp_path),
        }
    ]


def test_fs_markdown_formats_diagnostics_compactly():
    diagnostic = {
        "path": "tests/test_loop.py",
        "range": {"start": {"line": 227, "character": 29}},
        "severity": 4,
        "code": None,
        "message": "`arguments` is unused",
        "related_information": [],
    }
    output = _fs_markdown({
        "execution": "sequential",
        "results": [
            {
                "key": "check",
                "status": "ok",
                "diagnostics": [
                    diagnostic,
                    {
                        **diagnostic,
                        "severity": 1,
                        "code": "unresolved-reference",
                        "message": "Name `config` is not defined",
                    },
                ],
            }
        ],
    })

    assert "Diagnostics: 2" in output
    assert "tests/test_loop.py:228:30: hint: `arguments` is unused" in output
    assert "error[unresolved-reference]: Name `config` is not defined" in output
    assert "related_information" not in output
    assert "**range:**" not in output
    assert "None" not in output


@pytest.mark.parametrize("selection", [{}, {"start_line": 1, "end_line": 1}])
@pytest.mark.parametrize("strip", [True, False])
def test_command_read_interprets_controls_before_markdown(
    command_outputs, selection, strip, capfdbinary
):
    directory, client = command_outputs
    raw = b"\x1b[31m50%\rDONE\x1b[K\x1b[0m\nsecond\n"
    path = directory / "arbitrary-name.bin"
    write_output(path, raw, kind="terminal")
    arguments = {
        "key": "inspect",
        "strip_ansi_colors": strip,
        "expect": {"expected_bytes": 10000},
        "ops": [{"key": "read", "op": "read", "path": str(path), **selection}],
    }

    output = invoke_tool(client, "fs", arguments)
    tool = client.find_tool("fs")
    model = tool.model_output(arguments, output)
    presentation = tool.present(arguments, output).render()

    assert "## read" in model
    assert "DONE" in model
    if strip:
        assert "50%" not in model
        assert "\x1b" not in model
    else:
        assert "50%\rDONE" in model
        assert "\x1b[31m" in model
    assert "<command-output " in presentation
    assert "50%" not in presentation
    assert "DONE" not in presentation
    assert path.read_bytes() == raw
    path.write_bytes(b"later output")
    display_xml(
        presentation,
        color=True,
        pygments_style=None,
        base_directory=directory.parent,
    )
    assert raw in capfdbinary.readouterr().out


def test_command_glob_read_keeps_each_terminal_state_separate(
    tmp_path, command_outputs
):
    directory, client = command_outputs
    write_output(directory / "a.bin", b"first\n", kind="terminal")
    write_output(
        directory / "b.bin", b"discard\x1b[2J\x1b[Hsecond\n", kind="terminal"
    )
    (tmp_path / "ordinary.txt").write_text("ordinary\n")
    arguments = {
        "key": "inspect",
        "expect": {"expected_bytes": 10000},
        "ops": [
            {"key": "raw", "op": "read", "path": "command_outputs/*.bin"},
            {"key": "plain", "op": "read", "path": "ordinary.txt"},
        ],
    }
    output = invoke_tool(client, "fs", arguments)
    tool = client.find_tool("fs")
    model = tool.model_output(arguments, output)

    assert "first" in model
    assert "second" in model
    assert "discard" not in model
    assert "ordinary" in model
    assert "## raw" in model and "## plain" in model
    presentation = tool.present(arguments, output).render()
    assert presentation.count("<command-output ") == 2
    assert "ordinary" in presentation
    assert "first" not in presentation and "second" not in presentation


def test_command_read_expectations_measure_model_text(tmp_path):
    result = ToolResult("line\n" * 60, details={"fs_display": []})

    output = evaluate_result(
        {"expected_lines": 0},
        result,
        tmp_path,
        elapsed_seconds=0,
        deadline_expired=False,
    )

    rejected = json.loads(output.text)["rejected_tool_result"]
    assert rejected["actual"]["lines"] == 60
    assert (tmp_path / rejected["output_file"]).read_text() == "line\n" * 60


def test_command_read_ledger_tracks_raw_bytes_and_view_mode(command_outputs):
    directory, client = command_outputs
    path = directory / "sample.log"
    write_output(path, b"\x1b[31mred\x1b[0m\n", kind="terminal")

    retained_reads = []

    def read(key, strip):
        arguments = {
            "expect": {"expected_bytes": 10000},
            "strip_ansi_colors": strip,
            "ops": [{"key": key, "op": "read", "path": str(path)}],
        }
        result = invoke_tool(
            client, "fs", arguments, read_context=ReadContext(retained_reads)
        )
        retained_reads.append(result.read_baselines)
        assert result.details is not None
        return result.details["results"][0]

    assert read("plain", strip=True)["content"] == "red"
    assert read("raw", strip=False)["content"] == "\x1b[31mred\x1b[0m\n"
    assert read("same", strip=True)["status"] == "unchanged"
    path.write_bytes(b"\x1b[32mred\x1b[0m\n")
    assert read("new-color", strip=True)["status"] == "changed"


def test_read_serves_content_then_marker_then_diff(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "notes.txt").write_text("alpha\nbeta\n")

    first_context = ReadContext()
    first = run_ops(
        client,
        {"key": "r1", "op": "read", "path": "notes.txt"},
        read_context=first_context,
    )
    second = run_ops(
        client,
        {"key": "r2", "op": "read", "path": "notes.txt"},
        read_context=ReadContext((first_context.updates,)),
    )
    (tmp_path / "notes.txt").write_text("alpha\nbeta\ngamma\n")
    third = run_ops(
        client,
        {"key": "r3", "op": "read", "path": "notes.txt"},
        read_context=ReadContext((first_context.updates,)),
    )

    assert first == [
        {
            "key": "r1",
            "status": "ok",
            "path": "notes.txt",
            "content": "alpha\nbeta\n",
            "cwd": str(tmp_path),
        }
    ]
    assert second == [
        {
            "key": "r2",
            "status": "unchanged",
            "path": "notes.txt",
            "cwd": str(tmp_path),
        }
    ]
    assert third[0]["status"] == "changed"
    assert "+gamma" in third[0]["diff"]


def test_read_ledger_identifies_a_file_across_path_spellings(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "sub").mkdir()
    (tmp_path / "notes.txt").write_text("alpha\n")

    first_context = ReadContext()
    first = run_ops(
        client,
        {"key": "r1", "op": "read", "path": "sub/../notes.txt"},
        read_context=first_context,
    )
    second = run_ops(
        client,
        {"key": "r2", "op": "read", "path": "notes.txt"},
        read_context=ReadContext((first_context.updates,)),
    )

    assert first[0]["status"] == "ok"
    assert second[0]["status"] == "unchanged"


def test_read_reports_missing_and_binary_files(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "blob.bin").write_bytes(b"\xff\xfe\x00")

    results = run_ops(
        client,
        {"key": "a", "op": "read", "path": "absent.txt"},
        {"key": "b", "op": "read", "path": "blob.bin"},
    )

    assert results[0]["status"] == "missing"
    assert results[1] == {
        "key": "b",
        "status": "binary",
        "path": "blob.bin",
        "bytes": 3,
        "cwd": str(tmp_path),
    }


def test_run_can_explicitly_use_zsh_and_returns_exit_status(workspace):
    tmp_path, _, client = workspace

    result = run_command(
        client, ["zsh", "-c", "print -r -- $ZSH_VERSION; pwd; exit 7"]
    )

    output_lines = Path(result["output_path"]).read_text().splitlines()
    assert result["status"] == "failed"
    assert result["exit_code"] == 7
    assert output_lines[0]
    assert output_lines[1] == str(tmp_path)


def test_run_changes_are_visible_to_later_fs_operations(workspace):
    _, _, client = workspace

    command_result = run_command(
        client, ["zsh", "-c", "print -r -- generated > generated.txt"]
    )
    results = run_ops(
        client, {"key": "r1", "op": "read", "path": "generated.txt"}
    )

    assert command_result["status"] == "ok"
    assert results[0]["content"] == "generated\n"


def test_run_times_out_with_partial_output(tmp_path):
    client = builtin_client(tmp_path, shell_timeout_seconds=0.2)

    result = run_command(client, ["zsh", "-c", "print -r -- early; sleep 5"])

    assert result["status"] == "timeout"
    assert "0.2" in result["reason"]
    assert "early" in Path(result["output_path"]).read_text()


@pytest.mark.parametrize("timeout", [121, 1200])
def test_run_timeout_override_does_not_change_default(tmp_path, timeout):
    client = builtin_client(tmp_path, shell_timeout_seconds=0)
    command = [sys.executable, "-c", "print('finished')"]

    overridden = call_tool(
        client, "run", {"command": command, "timeout_seconds": timeout}
    )
    default = run_command(client, command)

    assert overridden["status"] == "ok"
    assert Path(overridden["output_path"]).read_bytes() == b"finished\n"
    assert default["status"] == "timeout"
    assert "0 seconds" in default["reason"]


@pytest.mark.parametrize(
    "timeout", [0, -1, 1201, True, "600", None, float("inf"), float("nan")]
)
def test_run_rejects_invalid_timeout_before_execution(workspace, timeout):
    root, _, client = workspace
    marker = root / "executed"
    result = call_tool(
        client,
        "run",
        {"command": ["touch", str(marker)], "timeout_seconds": timeout},
    )

    assert "timeout_seconds" in result["error"]
    assert not marker.exists()


def test_run_timeout_override_preserves_partial_output(workspace):
    _, _, client = workspace

    result = call_tool(
        client,
        "run",
        {
            "command": ["zsh", "-c", "print -r -- early; sleep 60"],
            "timeout_seconds": 0.2,
        },
    )

    assert result["status"] == "timeout"
    assert "0.2 seconds" in result["reason"]
    assert b"early" in Path(result["output_path"]).read_bytes()


def test_run_can_be_interrupted(workspace):
    tmp_path, _, client = workspace
    cancel = Cancellation()
    result = []

    def call():
        result.append(run_command(client, ["sleep", "60"], cancel))

    thread = threading.Thread(target=call)
    thread.start()
    cancel.cancel()
    thread.join(timeout=2)

    assert not thread.is_alive()
    assert result == [
        {
            "key": "run",
            "status": "interrupted",
            "elapsed_ms": result[0]["elapsed_ms"],
            "output_path": result[0]["output_path"],
            "cwd": str(tmp_path),
        }
    ]


def test_run_output_is_truncated_with_a_visible_marker(tmp_path):
    client = builtin_client(tmp_path, max_shell_output_bytes=100)

    result = run_command(
        client, ["zsh", "-c", "head -c 1000 /dev/zero | tr '\\0' 'x'"]
    )

    assert result["status"] == "ok"
    assert Path(result["output_path"]).read_bytes().startswith(b"x" * 100)


def test_run_requires_string_argument_list(workspace):
    _, _, client = workspace

    result = run_command(client, None)

    assert result["status"] == "error"
    assert result["elapsed_ms"] >= 0


def test_read_glob_writes_labeled_markdown_with_line_ranges(workspace):
    tmp_path, _, client = workspace
    source = tmp_path / "src"
    source.mkdir()
    (source / "main.py").write_text("first\nsecond\nthird\n")
    (source / "settings.toml").write_text("one = 1\ntwo = 2\n")

    output = call_ops(
        client,
        {
            "key": "range",
            "op": "read",
            "path": "src/*",
            "start_line": 2,
            "end_line": 2,
            "line_numbers": True,
        },
    )
    expected = "## src/main.py — lines 2-2\n\n```python\n2 | second\n```"
    assert output.startswith("# fs\n\n")
    assert "## range\n" in output
    assert "range — ok" not in output
    assert expected in output
    assert "## src/settings.toml — lines 2-2" in output
    assert "```toml\n2 | two = 2\n```" in output


def test_read_rejects_directory_paths(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "src").mkdir()

    result = run_ops(client, {"key": "directory", "op": "read", "path": "src"})[
        0
    ]

    assert result == {
        "key": "directory",
        "status": "error",
        "path": "src",
        "cwd": str(tmp_path),
        "reason": (
            "read path is a directory; use glob to list files, then read "
            "specific files or a narrow glob"
        ),
    }


def test_file_markdown_retains_non_success_status(workspace):
    _, _, client = workspace

    output = call_ops(
        client, {"key": "missing", "op": "read", "path": "missing.txt"}
    )

    assert "## missing — missing" in output


def test_read_glob_writes_only_matching_files(workspace):
    tmp_path, _, client = workspace
    source = tmp_path / "src"
    source.mkdir()
    (source / "main.py").write_text("pass\n")
    (source / "notes.txt").write_text("notes\n")

    output = call_ops(
        client, {"key": "glob-read", "op": "read", "path": "**/*.py"}
    )
    assert output.startswith("# fs\n\n")
    assert "## glob-read\n" in output
    assert "glob-read — ok" not in output
    assert "## src/main.py\n\n```python\npass\n```" in output
    assert "notes.txt" not in output


def test_ripgrep_and_fs_glob_share_one_executor(tmp_path):
    class FakeRipgrep:
        def search(
            self, pattern, _cancel, *, cwd, selection, paths, fixed_strings
        ):
            return {
                "status": "ok",
                "matches": [{"pattern": pattern}],
                "cwd": cwd,
            }

        def glob(self, pattern, _cancel, *, cwd, selection):
            return {"status": "ok", "paths": [pattern], "cwd": cwd}

    server = make_builtin_server(
        tmp_path,
        UndoManager(tmp_path / "session" / "undo"),
        ripgrep_executor=FakeRipgrep(),
    )
    client = ToolClient(server)

    search = call_tool(
        client, "ripgrep", {"pattern": "needle", "cwd": str(tmp_path)}
    )
    glob = run_ops(client, {"key": "g1", "op": "glob", "pattern": "**/*.py"})

    assert search["matches"] == [{"pattern": "needle"}]
    assert glob[0]["paths"] == ["**/*.py"]
    assert search["cwd"] == glob[0]["cwd"] == str(tmp_path)
    assert "git" not in [tool["name"] for tool in client.responses_tools()]


def test_patch_applies_add_update_and_delete_sections(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "keep.py").write_text("a\nb\n")
    (tmp_path / "gone.py").write_text("x\n")
    document = patch_document(
        "*** Update File: keep.py",
        "@@",
        " a",
        "-b",
        "+B",
        "*** Add File: fresh.py",
        "+created = True",
        "*** Delete File: gone.py",
    )

    results = run_ops(
        client, {"key": "p1", "op": "patch", "document": document}
    )

    assert results[0]["status"] == "applied"
    assert [f["status"] for f in results[0]["files"]] == ["applied"] * 3
    assert results[0]["diff"] == "".join(
        file["diff"] for file in results[0]["files"]
    )
    assert "--- keep.py\n+++ keep.py\n" in results[0]["diff"]
    assert "--- /dev/null\n+++ fresh.py\n" in results[0]["diff"]
    assert "--- gone.py\n+++ /dev/null\n" in results[0]["diff"]
    assert (tmp_path / "keep.py").read_text() == "a\nB\n"
    assert (tmp_path / "fresh.py").read_text() == "created = True\n"
    assert not (tmp_path / "gone.py").exists()


def test_patch_reports_partial_success_per_file(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "good.py").write_text("old\n")
    document = patch_document(
        "*** Update File: good.py",
        "@@",
        "-old",
        "+new",
        "*** Update File: missing.py",
        "@@",
        "-nope",
        "+never",
    )

    results = run_ops(
        client, {"key": "p1", "op": "patch", "document": document}
    )

    assert results[0]["status"] == "partial"
    statuses = {f["path"]: f["status"] for f in results[0]["files"]}
    assert statuses == {"good.py": "applied", "missing.py": "failed"}
    assert "--- good.py\n+++ good.py\n" in results[0]["diff"]
    assert "missing.py" not in results[0]["diff"]
    assert (tmp_path / "good.py").read_text() == "new\n"


def test_patch_move_renames_while_updating(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "old.py").write_text("value = 1\n")
    document = patch_document(
        "*** Update File: old.py",
        "*** Move to: new.py",
        "@@",
        "-value = 1",
        "+value = 2",
    )

    results = run_ops(
        client, {"key": "p1", "op": "patch", "document": document}
    )

    assert results[0]["files"][0]["moved_to"] == "new.py"
    assert results[0]["files"][0]["diff"].startswith("--- old.py\n+++ new.py\n")
    assert not (tmp_path / "old.py").exists()
    assert (tmp_path / "new.py").read_text() == "value = 2\n"


def test_patch_move_without_content_change_still_reports_diff(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "old.py").write_text("value = 1\n")
    document = patch_document(
        "*** Update File: old.py",
        "*** Move to: new.py",
        "@@",
        "-value = 1",
        "+value = 1",
    )

    result = run_ops(
        client, {"key": "p1", "op": "patch", "document": document}
    )[0]

    assert result["diff"] == "--- old.py\n+++ new.py\n"


def test_patch_diff_marks_missing_final_newlines(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "file.txt").write_text("before")
    document = patch_document(
        "*** Update File: file.txt", "@@", "-before", "+after"
    )

    result = run_ops(
        client, {"key": "p1", "op": "patch", "document": document}
    )[0]

    assert result["diff"].count("\\ No newline at end of file") == 2


def test_patch_move_rejects_existing_destination_without_data_loss(workspace):
    tmp_path, _, client = workspace
    source = tmp_path / "old.py"
    destination = tmp_path / "new.py"
    source.write_text("source\n")
    destination.write_text("destination\n")
    document = patch_document(
        "*** Update File: old.py",
        "*** Move to: new.py",
        "@@",
        "-source",
        "+updated",
    )

    result = run_ops(client, {"key": "p1", "op": "patch", "document": document})

    assert result[0]["status"] == "failed"
    assert result[0]["files"][0]["reason"] == "move destination exists"
    assert source.read_text() == "source\n"
    assert destination.read_text() == "destination\n"


def test_malformed_document_and_duplicate_keys_are_reported(workspace):
    tmp_path, _, client = workspace

    first = run_ops(
        client, {"key": "p1", "op": "patch", "document": "not a patch"}
    )
    second = run_ops(client, {"key": "p1", "op": "read", "path": "x"})

    assert first[0]["status"] == "malformed"
    assert second[0] == {
        "key": "p1",
        "status": "error",
        "reason": "duplicate key",
        "cwd": str(tmp_path),
    }


def test_undo_reverts_every_file_of_a_patch(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "keep.py").write_text("a\n")
    (tmp_path / "gone.py").write_text("x\n")
    document = patch_document(
        "*** Update File: keep.py",
        "@@",
        "-a",
        "+A",
        "*** Add File: fresh.py",
        "+temp",
        "*** Delete File: gone.py",
    )
    run_ops(client, {"key": "p1", "op": "patch", "document": document})

    results = run_ops(client, {"key": "u1", "op": "undo", "of": "p1"})

    assert results[0]["status"] == "reverted"
    assert "--- keep.py\n+++ keep.py\n" in results[0]["diff"]
    assert "--- fresh.py\n+++ /dev/null\n" in results[0]["diff"]
    assert "--- /dev/null\n+++ gone.py\n" in results[0]["diff"]
    assert (tmp_path / "keep.py").read_text() == "a\n"
    assert not (tmp_path / "fresh.py").exists()
    assert (tmp_path / "gone.py").read_text() == "x\n"


def test_undo_conflicts_when_disk_moved_on(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "file.py").write_text("a\n")
    document = patch_document("*** Update File: file.py", "@@", "-a", "+b")
    run_ops(client, {"key": "p1", "op": "patch", "document": document})
    (tmp_path / "file.py").write_text("c\n")

    results = run_ops(client, {"key": "u1", "op": "undo", "of": "p1"})

    assert results[0]["status"] == "conflict"
    assert (tmp_path / "file.py").read_text() == "c\n"
    unknown = run_ops(client, {"key": "u2", "op": "undo", "of": "p9"})
    assert unknown[0]["status"] == "error"


def test_failed_undo_remains_available_after_conflict_is_removed(workspace):
    tmp_path, _, client = workspace
    path = tmp_path / "file.py"
    path.write_text("value = 1\n")
    document = patch_document(
        "*** Update File: file.py", "@@", "-value = 1", "+value = 2"
    )
    run_ops(client, {"key": "p1", "op": "patch", "document": document})
    path.write_text("value = 3\n")

    conflict = run_ops(client, {"key": "u1", "op": "undo", "of": "p1"})
    path.write_text("value = 2\n")
    retry = run_ops(client, {"key": "u2", "op": "undo", "of": "p1"})

    assert conflict[0]["status"] == "conflict"
    assert retry[0]["status"] == "reverted"
    assert path.read_text() == "value = 1\n"


@pytest.mark.parametrize(
    ("before", "changed_line", "after_edit", "status", "expected"),
    [
        (
            "first = 1\nsecond = 1\n",
            "first",
            "first = 2\nsecond = 9\n",
            "reverted",
            "first = 1\nsecond = 9\n",
        ),
        ("value = 1\n", "value", "value = 2  \n", "conflict", "value = 2  \n"),
    ],
    ids=["outside-reversed-area", "whitespace-in-reversed-area"],
)
def test_undo_checks_for_concurrent_edits_in_reversed_area(
    workspace, before, changed_line, after_edit, status, expected
):
    tmp_path, _, client = workspace
    path = tmp_path / "file.py"
    path.write_text(before)
    document = patch_document(
        "*** Update File: file.py",
        "@@",
        f"-{changed_line} = 1",
        f"+{changed_line} = 2",
    )
    run_ops(client, {"key": "p1", "op": "patch", "document": document})
    path.write_text(after_edit)

    result = run_ops(client, {"key": "u1", "op": "undo", "of": "p1"})

    assert result[0]["status"] == status
    assert path.read_text() == expected


def test_undo_history_survives_server_restart(tmp_path):
    undo_directory = tmp_path / "session" / "undo"
    path = tmp_path / "file.py"
    path.write_text("before\n")
    first_manager = UndoManager(undo_directory)
    first_client = ToolClient(make_builtin_server(tmp_path, first_manager))
    document = patch_document(
        "*** Update File: file.py", "@@", "-before", "+after"
    )
    run_ops(first_client, {"key": "p1", "op": "patch", "document": document})

    second_manager = UndoManager(undo_directory)
    second_client = ToolClient(make_builtin_server(tmp_path, second_manager))
    result = run_ops(second_client, {"key": "u1", "op": "undo", "of": "p1"})

    assert result[0]["status"] == "reverted"
    assert path.read_text() == "before\n"
    assert undo_directory.is_dir()


@pytest.mark.parametrize(
    "workspace",
    ["workspace", "nested/" + "long-" * 30, "unicode-\u00e9\u65e5\u672c\u8a9e"],
    ids=["short", "long", "unicode"],
)
def test_patch_reports_when_undo_history_was_evicted(tmp_path, workspace):
    tmp_path = tmp_path / workspace
    tmp_path.mkdir(parents=True)
    path = tmp_path / "file.py"
    sizing_directory = tmp_path / "sizing"
    sizing = UndoManager(sizing_directory)
    assert sizing.remember("p1", [(path, "a\n", "bb\n")])
    assert sizing.remember("p2", [(path, "bb\n", "cccc\n")])
    record_sizes = [
        entry.stat().st_size
        for entry in sizing_directory.glob("*.json")
        if entry.name != "index.json"
    ]
    assert len(record_sizes) == 2
    # Fit either actual record, never both. No path-length or encoding guesses.
    undo_manager = UndoManager(
        tmp_path / "session" / "undo", max_bytes=max(record_sizes)
    )
    server = make_builtin_server(tmp_path, undo_manager)
    client = ToolClient(server)
    (tmp_path / "file.py").write_text("a\n")
    first = patch_document("*** Update File: file.py", "@@", "-a", "+bb")
    second = patch_document("*** Update File: file.py", "@@", "-bb", "+cccc")

    first_result = run_ops(
        client, {"key": "p1", "op": "patch", "document": first}
    )
    second_result = run_ops(
        client, {"key": "p2", "op": "patch", "document": second}
    )
    old_undo = run_ops(client, {"key": "u1", "op": "undo", "of": "p1"})

    assert first_result[0]["undoable"] is True
    assert second_result[0]["undoable"] is True
    assert old_undo[0]["status"] == "error"
    latest_undo = run_ops(client, {"key": "u2", "op": "undo", "of": "p2"})
    assert latest_undo[0]["status"] == "reverted"
    assert path.read_text() == "bb\n"


def test_diagnostics_for_missing_file_reports_missing(
    unavailable_python_workspace,
):
    tmp_path, client = unavailable_python_workspace

    result = run_ops(
        client, {"key": "d1", "op": "diagnostics", "path": "absent.py"}
    )

    assert result[0] == {
        "key": "d1",
        "status": "missing",
        "path": "absent.py",
        "cwd": str(tmp_path),
    }


def test_diagnostics_with_unstartable_server_is_an_error_result(
    unavailable_python_workspace,
):
    tmp_path, client = unavailable_python_workspace
    (tmp_path / "file.py").write_text("x = 1\n")

    result = run_ops(
        client, {"key": "d1", "op": "diagnostics", "path": "file.py"}
    )

    assert result[0]["status"] == "error"
    assert "clive-no-such-binary" in result[0]["reason"]


def test_python_patch_applies_when_language_server_cannot_start(
    unavailable_python_workspace,
):
    tmp_path, client = unavailable_python_workspace
    document = patch_document("*** Add File: made.py", "+x = 1")

    result = run_ops(client, {"key": "p1", "op": "patch", "document": document})

    assert result[0]["status"] == "applied"
    assert (tmp_path / "made.py").read_text() == "x = 1\n"
    assert "clive-no-such-binary" in result[0]["diagnostics_error"]


def test_unexpected_os_error_fails_section_and_batch_continues(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "blocker").write_text("i am a file\n")
    (tmp_path / "readable.txt").write_text("still served\n")
    document = patch_document("*** Add File: blocker/child.py", "+x = 1")

    results = run_ops(
        client,
        {"key": "p1", "op": "patch", "document": document},
        {"key": "r1", "op": "read", "path": "readable.txt"},
    )

    assert results[0]["status"] == "failed"
    assert "Error" in results[0]["files"][0]["reason"]
    assert results[1]["status"] == "ok"
    assert results[1]["content"] == "still served\n"


def test_patch_journals_successful_sections_after_os_error(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "blocker").write_text("i am a file\n")
    document = patch_document(
        "*** Add File: before.py",
        "+before = True",
        "*** Add File: blocker/child.py",
        "+never = True",
        "*** Add File: after.py",
        "+after = True",
    )

    result = run_ops(
        client, {"key": "p1", "op": "patch", "document": document}
    )[0]
    undo = run_ops(client, {"key": "u1", "op": "undo", "of": "p1"})[0]

    assert result["status"] == "partial"
    assert [file["status"] for file in result["files"]] == [
        "applied",
        "failed",
        "applied",
    ]
    assert result["undoable"] is True
    assert undo["status"] == "reverted"
    assert not (tmp_path / "before.py").exists()
    assert not (tmp_path / "after.py").exists()


def test_python_patch_survives_a_language_server_crash(tmp_path):
    command = fake_lsp_command(tmp_path / "journal.jsonl", "crash")
    server = make_builtin_server(
        tmp_path,
        UndoManager(tmp_path / "session" / "undo"),
        modes=(make_python_mode(tmp_path, command),),
    )
    client = ToolClient(server)
    document = patch_document("*** Add File: made.py", "+x = 1")

    result = run_ops(client, {"key": "p1", "op": "patch", "document": document})

    assert result[0]["status"] == "applied"
    assert (tmp_path / "made.py").read_text() == "x = 1\n"
    # The crash can surface as EOF or a failed reply to server configuration.
    error = result[0]["diagnostics_error"]
    assert "language server" in error
    assert "stopped" in error or "Broken pipe" in error


def test_key_reuse_across_server_restart_is_reported_not_raised(tmp_path):
    undo_directory = tmp_path / "session" / "undo"
    (tmp_path / "file.py").write_text("a\n")
    document = patch_document("*** Update File: file.py", "@@", "-a", "+b")
    first_client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(undo_directory))
    )
    run_ops(first_client, {"key": "p1", "op": "patch", "document": document})

    second_client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(undo_directory))
    )
    reuse = patch_document("*** Update File: file.py", "@@", "-b", "+c")
    result = run_ops(
        second_client, {"key": "p1", "op": "patch", "document": reuse}
    )

    assert result[0] == {
        "key": "p1",
        "status": "error",
        "reason": "duplicate key",
        "cwd": str(tmp_path),
    }
    assert (tmp_path / "file.py").read_text() == "b\n"


def test_mutations_notify_subscribers_with_changed_paths(tmp_path):
    events = []

    class Recorder:
        def notify_changes(self, event, *, cancel=None):
            events.append(event)

    server = make_builtin_server(
        tmp_path, UndoManager(tmp_path / "undo"), modes=(Recorder(),)
    )
    client = ToolClient(server)
    document = patch_document("*** Add File: made.py", "+x = 1")

    run_ops(client, {"key": "p1", "op": "patch", "document": document})
    run_ops(client, {"key": "r1", "op": "read", "path": "made.py"})

    assert events == [
        {"changes": [{"path": str(tmp_path / "made.py"), "kind": "created"}]}
    ]


def test_own_edit_does_not_replace_a_full_read_baseline(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "file.py").write_text("a\n")
    document = patch_document("*** Update File: file.py", "@@", "-a", "+b")

    run_ops(client, {"key": "p1", "op": "patch", "document": document})
    results = run_ops(client, {"key": "r1", "op": "read", "path": "file.py"})

    assert results[0] == {
        "key": "r1",
        "status": "ok",
        "path": "file.py",
        "content": "b\n",
        "cwd": str(tmp_path),
    }


def test_tool_argument_decoder_rejects_malformed_json():
    with pytest.raises(ValueError, match="Expecting property name"):
        decode_tool_arguments("{not json")


def test_unknown_ops_fail_visibly(workspace):
    _, _, client = workspace

    results = run_ops(client, {"key": "z1", "op": "frobnicate"})

    assert results[0]["status"] == "error"
    assert "unknown op" in results[0]["reason"]


@pytest.mark.parametrize("arguments", [{}, {"ops": [None]}])
def test_malformed_tool_arguments_fail_visibly(workspace, arguments):
    _, _, client = workspace

    result = json.loads(invoke_tool(client, "fs", arguments).text)

    assert "error" in result
