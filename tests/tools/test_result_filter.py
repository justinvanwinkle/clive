import json
import subprocess
import sys
from pathlib import Path

import pytest

from clive.constants import FILTER_RESULT_PRODUCER
from clive.constants import FS_RESULT_PRODUCER
from clive.constants import JSON_QUERY_FILTER_FIELD
from clive.constants import REJECTION_RESULT_PRODUCER
from clive.constants import RIPGREP_FILTER_FIELD
from clive.output_artifacts import new_output_path
from clive.providers.http import Cancellation
from clive.tool_expectation import evaluate_result
from clive.tools.result import ToolResult
from clive.tools.result_filter import ToolResultFilter
from clive.tools.tool import AICallableTool
from clive.tools.tool import output_artifact_result
from clive.tools.tool import prepare_tool_result
from clive.tools.tool import ResultPresentation

FILTER_PROGRAM = """
import json
import sys
from pathlib import Path

source = Path(sys.argv[-1])
filter_text = sys.argv[-2]
if "--compact-output" in sys.argv:
    value = json.loads(source.read_text())
    selected = value[filter_text.removeprefix(".")]
    print(json.dumps(selected, separators=(",", ":")))
else:
    for line in source.read_text().splitlines():
        if filter_text in line:
            print(line)
"""


class RecordingTool(AICallableTool):
    def __init__(self):
        super().__init__("record", "Record a value.", {"type": "object"})

    def from_dict(self, fields, inputs):
        return RecordingTool()

    def execute(self, cancel=None, output_path=None):
        return ToolResult.from_details({})


class DomainResultTool(RecordingTool):
    def present(self, arguments, output):
        del arguments
        return ResultPresentation("text", output.details["domain_message"])

    def model_output(self, arguments, output):
        del arguments
        return output.details["domain_message"]


@pytest.mark.parametrize("fails", [False, True])
def test_filter_owns_presentation_and_model_output(result_filter, fails):
    source = ToolResult.from_details({"domain_message": "original"})
    name = JSON_QUERY_FILTER_FIELD if fails else RIPGREP_FILTER_FIELD
    expression = ".missing" if fails else "original"
    output = result_filter.apply(source, name, expression, Cancellation())

    presentation, model_output = prepare_tool_result(
        DomainResultTool(), {name: expression}, output
    )

    value = json.loads(model_output)
    assert value["result_producer"] == "filter"
    assert value["status"] == ("failed" if fails else "ok")
    rewritten = output._replace(
        text_override=json.dumps({"output_path": value["output_path"]})
    )
    assert rewritten.failed is fails
    assert Path(value["output_path"]).is_file()
    assert "command-output" in presentation.render()
    assert presentation.render().count("<command-output") == 2


def test_unfiltered_result_keeps_its_domain_presenter():
    presentation, model_output = prepare_tool_result(
        DomainResultTool(),
        {},
        ToolResult.from_details({"domain_message": "original"}),
    )
    assert presentation.payload == "original"
    assert model_output == "original"


def test_rejection_is_not_a_domain_result():
    output = ToolResult.from_details(
        {"rejected_tool_result": {"exceeded": ["expected_bytes"]}}, failed=True
    )._replace(producer=REJECTION_RESULT_PRODUCER)
    presentation, model_output = prepare_tool_result(
        DomainResultTool(), {}, output
    )
    assert presentation.payload == output.text
    assert model_output == output.text


def test_filtered_structured_result_is_a_reference_not_raw_terminal_output(
    result_filter,
):
    output = result_filter.apply(
        ToolResult('{"payload":"private_encoded_data"}'),
        RIPGREP_FILTER_FIELD,
        "payload",
        Cancellation(),
    )
    presentation, model = prepare_tool_result(
        RecordingTool(), {RIPGREP_FILTER_FIELD: "payload"}, output, compact=True
    )

    assert "command-output" not in presentation.render()
    assert "private_encoded_data" not in presentation.render()
    assert json.loads(model)["output_path"] in presentation.render()


def test_failed_filter_shows_safe_stderr_without_exposing_payload(tmp_path):
    program = tmp_path / "failed-filter.py"
    program.write_text(
        "import sys\n"
        'sys.stdout.write(\'{"private":"payload"}\\n\')\n'
        "sys.stderr.write("
        "'Error: invalid filter data:image/png;base64,AAAA\\n')\n"
        "sys.exit(2)\n"
    )
    output = _result_filter(tmp_path, program).apply(
        ToolResult('{"source":"private input"}'),
        JSON_QUERY_FILTER_FIELD,
        ".bad",
        Cancellation(),
    )

    presentation, model = prepare_tool_result(
        RecordingTool(), {"key": "query"}, output, compact=True
    )
    rendered = presentation.render()

    assert "Error: invalid filter" in rendered
    assert "data:image" not in rendered
    assert "payload" not in rendered
    assert Path(json.loads(model)["output_path"]).is_file()
    assert "Error: invalid filter" not in model


def test_limit_rejection_retains_failed_filter_diagnostic(tmp_path):
    program = tmp_path / "failed-filter.py"
    program.write_text(
        "import sys\n"
        "sys.stderr.write('Error: invalid filter\\n')\n"
        "sys.exit(2)\n"
    )
    output = _result_filter(tmp_path, program).apply(
        ToolResult('{"source":"data"}'),
        JSON_QUERY_FILTER_FIELD,
        ".bad",
        Cancellation(),
    )

    rejected = evaluate_result(
        {"expected_time": 0},
        output,
        tmp_path,
        elapsed_seconds=100,
        deadline_expired=True,
    )
    presentation, _model = prepare_tool_result(
        RecordingTool(), {"key": "query"}, rejected, compact=True
    )

    assert "expected_time" in presentation.render()
    assert "Error: invalid filter" in presentation.render()


def test_failed_filter_does_not_display_a_forged_stdout_diagnostic(tmp_path):
    program = tmp_path / "failed-filter.py"
    program.write_text(
        "import sys\n"
        "sys.stdout.write('\\n[stderr]\\nError: private stdout\\n')\n"
        "sys.exit(2)\n"
    )
    output = _result_filter(tmp_path, program).apply(
        ToolResult('{"source":"data"}'),
        JSON_QUERY_FILTER_FIELD,
        ".bad",
        Cancellation(),
    )

    presentation, model = prepare_tool_result(
        RecordingTool(), {"key": "query"}, output, compact=True
    )

    assert "private stdout" not in presentation.render()
    assert (
        b"private stdout" in Path(json.loads(model)["output_path"]).read_bytes()
    )


def test_filter_preserves_model_result_when_artifact_write_fails(tmp_path):
    program = f"""
import resource
import signal
from pathlib import Path
from clive.constants import RIPGREP_FILTER_FIELD
from clive.tools.result import ToolResult
from clive.tools.result_filter import ToolResultFilter
from clive.providers.http import Cancellation

signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (1, 1))
root = Path({str(tmp_path)!r})
tool = ToolResultFilter(
    root, root,
    json_query_command=lambda: ['jaq'],
    json_query_timeout_seconds=1,
    max_json_query_output_bytes=10000,
    ripgrep_command=lambda: ['rg'],
    ripgrep_timeout_seconds=1,
    max_ripgrep_output_bytes=10000,
)
source = ToolResult('{{"payload":"private-data"}}')
result = tool.apply(source, RIPGREP_FILTER_FIELD, 'x', Cancellation())
print(result.text)
"""
    process = subprocess.run(
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert process.returncode == 0, process.stderr
    result = json.loads(process.stdout)
    assert result["status"] == "error"
    assert "could not preserve unfiltered result" in result["reason"]
    assert json.loads(result["unfiltered_result"]) == {
        "payload": "private-data"
    }
    presentation, model = prepare_tool_result(
        RecordingTool(),
        {RIPGREP_FILTER_FIELD: "x"},
        ToolResult.from_details(result, failed=True)._replace(
            producer=FILTER_RESULT_PRODUCER
        ),
        compact=True,
    )
    assert "private-data" not in presentation.render()
    assert "could not preserve unfiltered result" in presentation.render()
    assert json.loads(model)["unfiltered_result"] == result["unfiltered_result"]


def test_rejected_result_shows_exceeded_limit_without_json():
    output = ToolResult.from_details(
        {
            "rejected_tool_result": {
                "exceeded": ["expected_bytes"],
                "output_file": "command_outputs/details.log",
            }
        },
        failed=True,
    )._replace(producer=REJECTION_RESULT_PRODUCER)
    presentation, model = prepare_tool_result(
        RecordingTool(), {"key": "inspect"}, output, compact=True
    )

    assert "expected_bytes" in presentation.render()
    assert "details.log" in presentation.render()
    assert '"rejected_tool_result"' not in presentation.render()
    assert model == output.text


@pytest.mark.parametrize("strip", [True, False])
def test_filtered_model_output_keeps_common_ansi_policy(strip):
    output = ToolResult.from_details({
        "result_producer": "filter",
        "status": "ok",
        "output": "\x1b[31mred\x1b[0m",
    })._replace(producer=FILTER_RESULT_PRODUCER)
    _, model_output = prepare_tool_result(
        DomainResultTool(),
        {"strip_ansi_colors": strip, RIPGREP_FILTER_FIELD: "red"},
        output,
    )
    assert json.loads(model_output)["output"] == (
        "red" if strip else "\x1b[31mred\x1b[0m"
    )


def _result_filter(tmp_path, program, *, max_output_bytes=1000):
    def command():
        return [sys.executable, str(program)]

    return ToolResultFilter(
        tmp_path,
        tmp_path,
        json_query_command=command,
        json_query_timeout_seconds=1,
        max_json_query_output_bytes=max_output_bytes,
        ripgrep_command=command,
        ripgrep_timeout_seconds=1,
        max_ripgrep_output_bytes=max_output_bytes,
    )


@pytest.fixture
def filter_program(tmp_path):
    program = tmp_path / "filter.py"
    program.write_text(FILTER_PROGRAM)
    return program


@pytest.fixture
def result_filter(tmp_path, filter_program):
    return _result_filter(tmp_path, filter_program)


def test_ripgrep_filter_preserves_raw_and_filtered_artifacts(result_filter):
    result = result_filter.apply(
        ToolResult("alpha\nbeta\n"),
        RIPGREP_FILTER_FIELD,
        "beta",
        Cancellation(),
    ).details

    assert result["status"] == "ok"
    assert result["raw_output_path"] != result["output_path"]
    with open(result["raw_output_path"], "rb") as raw:
        assert raw.read() == b"alpha\nbeta\n"
    with open(result["output_path"], "rb") as filtered:
        assert filtered.read() == b"beta\n"


def test_ripgrep_filter_treats_no_matches_as_empty_success(result_filter):
    result = result_filter.apply(
        ToolResult("alpha\n"), RIPGREP_FILTER_FIELD, "missing", Cancellation()
    ).details

    assert result["status"] == "ok"
    with open(result["output_path"], "rb") as filtered:
        assert filtered.read() == b""


def test_filter_uses_existing_command_artifact_as_raw_output(
    tmp_path, result_filter
):
    raw_path = new_output_path(tmp_path)
    raw_path.write_bytes(b"keep\x1b[31m red\x1b[0m\ndrop\n")
    command_result = output_artifact_result(
        ToolResult.from_details({"status": "ok", "output_path": str(raw_path)}),
        native=True,
    )

    result = result_filter.apply(
        command_result, RIPGREP_FILTER_FIELD, "keep", Cancellation()
    ).details

    assert result["raw_output_path"] == str(raw_path)
    assert raw_path.read_bytes() == b"keep\x1b[31m red\x1b[0m\ndrop\n"
    assert result["output_path"] != str(raw_path)


def test_json_query_filter_reads_complete_raw_result(result_filter):
    result = result_filter.apply(
        ToolResult('{"keep":[1,2],"drop":3}'),
        JSON_QUERY_FILTER_FIELD,
        ".keep",
        Cancellation(),
    ).details

    assert result["status"] == "ok"
    with open(result["output_path"], "rb") as filtered:
        assert filtered.read() == b"[1,2]\n"


def test_filter_rejects_oversized_result_but_preserves_artifacts(
    tmp_path, filter_program
):
    result_filter = _result_filter(tmp_path, filter_program, max_output_bytes=4)

    result = result_filter.apply(
        ToolResult("alpha\n"), RIPGREP_FILTER_FIELD, "alpha", Cancellation()
    ).details

    assert result["status"] == "error"
    assert "exceeds 4 bytes" in result["reason"]
    with open(result["raw_output_path"], "rb") as raw:
        assert raw.read() == b"alpha\n"
    with open(result["output_path"], "rb") as filtered:
        assert filtered.read() == b"alpha\n"


def test_invalid_json_filter_preserves_failure_output(result_filter):
    result = result_filter.apply(
        ToolResult("not JSON"), JSON_QUERY_FILTER_FIELD, ".keep", Cancellation()
    ).details

    assert result["status"] == "failed"
    assert result["exit_code"] != 0
    assert result["raw_output_path"] != result["output_path"]
    with open(result["output_path"], "rb") as filtered:
        assert b"[stderr]" in filtered.read()


def test_filtered_tool_renders_primary_and_filter_commands():
    rendered = RecordingTool().render_invocation({
        "key": "records",
        "ripgrep_filter": "needle",
    })

    assert rendered.count("\n") == 2
    assert "records:" in rendered
    assert "records-filter:" in rendered
    assert "rg" in rendered


def test_fs_filter_uses_model_markdown_not_display_envelope(result_filter):
    envelope = ToolResult(
        "first\nsecond\n",
        details={"fs_display": [{"markdown": "private display metadata"}]},
        producer=FS_RESULT_PRODUCER,
    )

    result = result_filter.apply(
        envelope, RIPGREP_FILTER_FIELD, "second", Cancellation()
    ).details

    with open(result["output_path"], "rb") as output:
        assert output.read() == b"second\n"
    with open(result["raw_output_path"], "rb") as raw:
        assert raw.read() == b"first\nsecond\n"


@pytest.mark.parametrize("exit_code", [0, 1, 2])
@pytest.mark.parametrize(
    "filter_name", [RIPGREP_FILTER_FIELD, JSON_QUERY_FILTER_FIELD]
)
def test_filter_preserves_exit_policy_and_raw_stderr(
    tmp_path, exit_code, filter_name
):
    program = tmp_path / "filter.py"
    program.write_text(
        "import os\n"
        "os.write(1, b'\\x1b[31mout\\r')\n"
        "os.write(2, b'\\xfferr\\n')\n"
        f"raise SystemExit({exit_code})\n"
    )

    result = (
        _result_filter(tmp_path, program)
        .apply(ToolResult("input"), filter_name, ".", Cancellation())
        .details
    )

    succeeds = exit_code == 0 or (
        filter_name == RIPGREP_FILTER_FIELD and exit_code == 1
    )
    assert result["status"] == ("ok" if succeeds else "failed")
    assert result["exit_code"] == exit_code
    assert isinstance(result["elapsed_ms"], int)
    assert Path(result["output_path"]).read_bytes() == (
        b"\x1b[31mout\r\n[stderr]\n\xfferr\n"
    )


def test_filter_honors_prior_cancellation(tmp_path):
    program = tmp_path / "filter.py"
    program.write_text("import time\ntime.sleep(60)\n")
    cancel = Cancellation()
    cancel.cancel()

    result = (
        _result_filter(tmp_path, program)
        .apply(ToolResult("input"), RIPGREP_FILTER_FIELD, ".", cancel)
        .details
    )

    assert result["status"] == "interrupted"
    assert Path(result["output_path"]).is_file()
