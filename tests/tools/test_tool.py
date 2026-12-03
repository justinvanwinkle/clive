import json

import pytest

from clive.tools.result import ToolResult
from clive.tools.server import FilesystemTool
from clive.tools.server import ReadCommandOutputTool
from clive.tools.server import RunTool
from clive.tools.tool import AICallableTool
from clive.tools.tool import displayed_command
from clive.tools.tool import Invocation
from clive.tools.tool import prepare_tool_result
from clive.tools.tool import ResultPresentation
from clive.tools.tool import safe_display_text


class StructuredTool(AICallableTool):
    def __init__(self):
        super().__init__("inspect", "Inspect a result.", {"type": "object"})

    def from_dict(self, fields, inputs):
        raise NotImplementedError

    def execute(self, cancel=None, output_path=None):
        raise NotImplementedError


def structured_result(details, *, failed=False):
    return ToolResult(json.dumps(details), failed=failed, details=details)


def test_structured_result_shows_summary_without_dumping_model_data():
    result = structured_result({
        "cwd": "/workspace",
        "results": [{"server": "ty", "icon": "unique_encoded_payload"}],
    })
    compact, model = prepare_tool_result(
        StructuredTool(), {}, result, compact=True, detail_path="/session/log"
    )

    assert "inspect" in compact.payload
    assert "/session/log" in compact.payload
    assert "unique_encoded_payload" not in compact.payload
    assert model == result.text


def test_display_override_does_not_replace_model_content():
    output = ToolResult("provider text", display_text="display text")

    presentation, model = prepare_tool_result(StructuredTool(), {}, output)

    assert presentation.payload == "display text"
    assert model == "provider text"


def test_success_presentation_does_not_infer_failure_from_details():
    result = structured_result({"status": "error", "error": "domain data"})

    presentation, model = prepare_tool_result(
        StructuredTool(), {}, result, compact=True
    )

    assert presentation.kind == "markdown"
    assert "domain data" not in presentation.payload
    assert model == result.text


def test_structured_error_preserves_reason_without_dumping_envelope():
    result = structured_result(
        {"error": "permission denied", "data": {"private": 1}}, failed=True
    )
    compact, model = prepare_tool_result(
        StructuredTool(), {"key": "query"}, result, compact=True
    )

    assert "permission denied" in compact.render()
    assert '"private"' not in compact.render()
    assert model == result.text


def test_structured_result_displays_nested_server_failures():
    result = structured_result(
        {
            "error": "one or more requests failed",
            "results": [{"server": "ty", "error": "server stopped"}],
        },
        failed=True,
    )
    compact, _model = prepare_tool_result(
        StructuredTool(), {"key": "query"}, result, compact=True
    )

    assert "ty" in compact.render()
    assert "server stopped" in compact.render()


def test_presentation_failure_reports_error_and_preserves_model_result():
    class BrokenPresentation(StructuredTool):
        def present(self, arguments, output):
            message = "invalid result format"
            raise ValueError(message)

    output = '{"secret":"private-payload"}'
    compact, model = prepare_tool_result(
        BrokenPresentation(),
        {"key": "inspect"},
        ToolResult(output),
        compact=True,
    )

    assert "invalid result format" in compact.render()
    assert "private-payload" not in compact.render()
    assert model == output


def test_nested_invocation_arguments_are_summarized():
    invocation = Invocation(
        "inspect",
        ("mcp_call",),
        (("arguments", {"secret": "encoded_payload"}), ("paths", ["a", "b"])),
    )

    rendered = invocation.render()
    assert "<1 fields>" in rendered
    assert "<2 items>" in rendered
    assert "encoded_payload" not in rendered


def test_invocation_hides_structured_resource_labels():
    invocation = Invocation(
        "inspect", ("fs",), resources=(('{"secret":"private-resource"}', 1),)
    )

    rendered = invocation.render()
    assert "inspect" in rendered
    assert "private-resource" not in rendered


def test_invocation_hides_structured_key_and_malformed_command():
    key = '{"secret":"key-payload"}'
    rendered = RunTool(None).render_invocation({
        "key": key,
        "command": ["echo", {"secret": "command-payload"}],
    })

    assert "run" in rendered
    assert "key-payload" not in rendered
    assert "command-payload" not in rendered


def test_invocation_hides_json_in_command_and_filter_arguments():
    command = RunTool(None).render_invocation({
        "command": ["curl", "--data", '{"secret":"command-payload"}']
    })
    filtered = StructuredTool().render_invocation({
        "json_query_filter": '{"secret":"filter-payload"}'
    })

    assert "curl" in command
    assert "--data" in command
    assert "command-payload" not in command
    assert "jaq" in filtered
    assert "filter-payload" not in filtered


def test_safe_text_preserves_bracketed_filenames_and_handles_deep_json():
    assert safe_display_text("module[1].py") == "module[1].py"
    assert safe_display_text('file-{"secret":"private"}') == "file-"
    assert safe_display_text('file-["private"]') == "file-"
    assert safe_display_text("file-[1,2]") == "file-"
    assert safe_display_text("reason: {}") == "reason:"
    assert safe_display_text("reason: []") == "reason:"
    nested = "[" * 2000 + "0" + "]" * 2000
    assert safe_display_text(nested) == "details omitted"


def test_safe_text_preserves_plain_long_query_but_hides_encoded_data():
    query = "x" * 150
    assert safe_display_text(query) == query
    assert safe_display_text(".users[] | .name") == ".users[] | .name"
    encoded = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef0123456789-_" * 4
    assert safe_display_text(encoded) == "details omitted"
    assert safe_display_text("failure: eyJzZWNyZXQiOiJzZWNyZXQifQ==") == (
        "failure:"
    )
    assert (
        safe_display_text(
            "invalid token eyJhbGciOiJIUzI1NiJ9."
            "eyJzdWIiOiIxMjM0NTY3ODkwIn0.dGVzdA"
        )
        == "invalid token"
    )


def test_human_summary_keeps_actionable_details_after_long_report():
    class ReportTool(StructuredTool):
        def present(self, arguments, output):
            return ResultPresentation(
                "text", "Readable item\n" * 30 + "Warning: disk unavailable"
            )

    compact, _model = prepare_tool_result(
        ReportTool(), {}, structured_result({"status": "ok"}), compact=True
    )

    assert "Readable item" in compact.payload
    assert "Warning: disk unavailable" in compact.payload


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (
            ["/home/x/.cache/clive/ripgrep/ripgrep-15.2.0-linux-x64/rg", "."],
            "rg .",
        ),
        (["/opt/jaq", "--", "/var/lib/data.json"], "jaq -- /var/lib/data.json"),
        (["/opt/jaq", "--", ".x | .y"], "jaq -- '.x | .y'"),
    ],
    ids=["executable-basename", "complete-argument-path", "quoted-argument"],
)
def test_displayed_command(command, expected):
    assert displayed_command(command) == expected


def test_background_launch_is_not_presented_as_an_error():
    presentation = RunTool(None).present(
        {},
        structured_result({
            "id": "abcdefgh",
            "name": "run",
            "status": "running",
            "output_file": "command_outputs/abcdefgh_output.log",
        }),
    )

    assert presentation.kind == "empty"
    assert presentation.render() is None


def test_nonzero_exit_presentation_shows_output_and_exit_code(tmp_path):
    output_path = tmp_path / "output.log"
    output_path.write_text("type failure details\n")
    presentation = RunTool(None).present(
        {},
        structured_result(
            {
                "status": "failed",
                "exit_code": 7,
                "output_path": str(output_path),
            },
            failed=True,
        ),
    )

    assert presentation.kind == "error"
    assert presentation.payload == "exit code 7"
    rendered = presentation.render()
    assert f'<command-output path="{output_path.name}"/>' in rendered
    assert "run: error: exit code 7" in rendered


@pytest.mark.parametrize(
    ("output_text", "expected"),
    [
        ("plain \x1b[31mred\x1b[0m \x1b[2Kkept", "          kept"),
        (
            (
                "\x1b[?25lLoading: [>   ] 25%\r"
                "Loading: [==> ] 75%\r"
                "Loading: [====] 100% DONE\x1b[K\x1b[?25h"
            ),
            "Loading: [====] 100% DONE",
        ),
    ],
    ids=["erase-line", "progress-updates"],
)
def test_run_renders_terminal_output_for_model_by_default(
    output_text, expected
):
    tool = RunTool(None)
    output = structured_result({"status": "ok", "output": output_text})

    result = json.loads(tool.model_output({}, output))
    assert result["output"] == expected


def test_run_returns_nonzero_exit_output_to_model():
    tool = RunTool(None)
    output = structured_result(
        {
            "status": "failed",
            "exit_code": 7,
            "output": "type failure details\n",
        },
        failed=True,
    )

    result = json.loads(tool.model_output({}, output))
    assert result["status"] == "failed"
    assert result["output"] == "type failure details\n"


def test_run_can_preserve_ansi_sgr_in_model_output():
    tool = RunTool(None)
    output = structured_result({"output": "\x1b[38;2;120;200;140mgreen\x1b[0m"})

    assert (
        tool.model_output({"strip_ansi_colors": False}, output) == output.text
    )


def test_ansi_stripping_does_not_change_terminal_presentation(tmp_path):
    output_path = tmp_path / "output.log"
    output_path.write_bytes(b"\x1b[31mred\x1b[0m")
    tool = RunTool(None)
    result = structured_result({
        "status": "ok",
        "output_path": str(output_path),
    })

    assert tool.model_output({}, result) == result.text
    presentation = tool.present({}, result)
    assert presentation.kind == "raw"
    assert presentation.payload == str(output_path)


def test_run_schema_documents_model_only_ansi_stripping():
    field = RunTool(None).input_schema["properties"]["strip_ansi_colors"]

    assert field["default"] is True
    assert "sent to the AI" in field["description"]
    assert "Terminal display always preserves" in field["description"]


def test_file_reads_strip_ansi_sgr_but_other_fs_operations_do_not():
    tool = FilesystemTool(None)
    output = "\x1b[31mred\x1b[0m"

    read = {"ops": [{"op": "read"}]}
    glob = {"ops": [{"op": "glob"}]}
    assert tool.model_output(read, ToolResult(output)) == "red"
    assert tool.model_output(glob, ToolResult(output)) == output


def test_read_command_output_supports_ansi_stripping():
    tool = ReadCommandOutputTool(None)

    field = tool.input_schema["properties"]["strip_ansi_colors"]
    assert field["default"] is True
