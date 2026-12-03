import json
import os
import sys
import threading
import time
from pathlib import Path
from queue import Queue

import pytest

from clive.editing.undo import UndoManager
from clive.modes.managed import platform_directory
from clive.output_artifacts import invalidate_output_provenance
from clive.output_artifacts import record_output
from clive.paths import managed_cache_root
from clive.providers.http import Cancellation
from clive.tools.json_query import _install_jaq
from clive.tools.json_query import _jaq_asset
from clive.tools.json_query import JaqEnvironment
from clive.tools.json_query import JaqError
from clive.tools.json_query import JsonQueryExecutor
from clive.tools.result import ToolResult
from clive.tools.server import JsonQueryTool
from clive.tools.server import ToolClient
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool


def write_script(path, source):
    path.write_text(source)
    return lambda: [sys.executable, str(path)]


def executor(tmp_path, command, *, timeout=1):
    return JsonQueryExecutor(
        tmp_path, tmp_path, command, timeout_seconds=timeout
    )


def query_tool_result(tmp_path, command, arguments):
    client = ToolClient(
        make_builtin_server(
            tmp_path, UndoManager(tmp_path / "undo"), json_query_command=command
        )
    )
    call = {**arguments, "expect": {"expected_bytes": 100000}}
    output = run_tool(client, "json_query", call)
    return client.find_tool("json_query"), output


def test_executor_queries_json_file_and_preserves_filter(tmp_path):
    (tmp_path / "input.json").write_text('[true,3,"é",null]')
    command = write_script(
        tmp_path / "jaq.py",
        "import json, sys\n"
        "value = {'argv': sys.argv[1:], "
        "'input': json.load(open(sys.argv[-1]))}\n"
        "print(json.dumps(value, separators=(',', ':')))\n",
    )
    query = executor(tmp_path, command)
    filter_text = "map(select(.active)) | sort_by(.name)"

    result = query.execute(filter_text, "input.json", Cancellation())

    assert result["status"] == "ok"
    value = json.loads(Path(result["output_path"]).read_text())
    assert value["argv"] == [
        "--compact-output",
        "--monochrome-output",
        "--",
        filter_text,
        "input.json",
    ]
    assert value["input"] == [True, 3, "é", None]


def test_executor_artifact_preserves_raw_bytes_and_stderr_order(tmp_path):
    command = write_script(
        tmp_path / "jaq.py",
        "import os\nos.write(1, b'\\x1b[31mout\\r')\n"
        "os.write(2, b'\\xfferr\\n')\n",
    )

    result = executor(tmp_path, command).execute(
        ".", "input.json", Cancellation()
    )

    assert result["status"] == "ok"
    assert Path(result["output_path"]).read_bytes() == (
        b"\x1b[31mout\r\n[stderr]\n\xfferr\n"
    )


def test_executor_reports_the_command_it_ran(tmp_path):
    command = write_script(tmp_path / "jaq.py", "print('1')\n")

    result = executor(tmp_path, command).execute(
        ".x | .y", "input.json", Cancellation()
    )

    assert result["status"] == "ok"
    # The executable is named, not located, so the display does not
    # restate the interpreter's install path on every query.
    assert result["command"].startswith(f"{Path(sys.executable).name} ")
    assert result["command"].endswith("-- '.x | .y' input.json")


def test_executor_times_out_and_kills_process_group(tmp_path):
    command = write_script(tmp_path / "jaq.py", "import time\ntime.sleep(60)\n")

    result = executor(tmp_path, command, timeout=0.01).execute(
        ".", "input.json", Cancellation()
    )

    assert result["status"] == "timeout"
    assert "0.01 seconds" in result["reason"]


def test_executor_honors_shell_cancellation(tmp_path):
    command = write_script(tmp_path / "jaq.py", "import time\ntime.sleep(60)\n")
    cancel = Cancellation()
    results = Queue()
    thread = threading.Thread(
        target=lambda: results.put(
            executor(tmp_path, command).execute(".", "input.json", cancel)
        )
    )

    thread.start()
    time.sleep(0.05)
    cancel.cancel()
    thread.join(timeout=2)

    assert not thread.is_alive()
    assert results.get_nowait()["status"] == "interrupted"


@pytest.mark.parametrize(
    ("system", "machine", "asset"),
    [
        ("Darwin", "arm64", "jaq-aarch64-apple-darwin"),
        ("Darwin", "x86_64", "jaq-x86_64-apple-darwin"),
        ("Linux", "aarch64", "jaq-aarch64-unknown-linux-gnu"),
        ("Linux", "amd64", "jaq-x86_64-unknown-linux-gnu"),
    ],
)
def test_jaq_asset_supports_clive_platforms(
    monkeypatch, system, machine, asset
):
    monkeypatch.setattr("platform.system", lambda: system)
    monkeypatch.setattr("platform.machine", lambda: machine)

    selected, digest = _jaq_asset("3.1.1")

    assert selected == asset
    assert len(digest) == 64


def test_json_query_compact_shows_stderr_diagnostic_and_preserves_bytes(
    tmp_path,
):
    (tmp_path / "input.json").write_text('{"a": 1}')
    script = write_script(
        tmp_path / "jaq.py",
        "import sys\n"
        'sys.stdout.write(\'{"stdout_secret":"sensitive"}\\n\')\n'
        "sys.stderr.write('Error: expected term\\n  further details\\n')\n"
        "sys.exit(2)\n",
    )
    arguments = {"key": "query-key", "filter": ".x", "path": "input.json"}
    tool, raw_output = query_tool_result(tmp_path, script, arguments)
    result = json.loads(raw_output.text)
    assert result["status"] == "failed"
    assert result["exit_code"] == 2
    artifact_path = Path(result["output_path"])
    original_bytes = artifact_path.read_bytes()
    assert b"stdout_secret" in original_bytes
    assert b"Error: expected term" in original_bytes

    compact = tool.present_compact(arguments, raw_output)
    rendered = compact.render()

    assert "exit code 2: Error: expected term" in rendered
    assert str(artifact_path) in rendered
    assert "stdout_secret" not in rendered
    assert "sensitive" not in rendered
    assert artifact_path.read_bytes() == original_bytes


def test_json_query_compact_omits_embedded_data_uri_in_stderr(tmp_path):
    (tmp_path / "input.json").write_text("{}")
    script = write_script(
        tmp_path / "jaq.py",
        "import sys\n"
        "sys.stderr.write('data:image/png;base64,AAAA\\n')\n"
        "sys.exit(1)\n",
    )
    arguments = {"key": "query-key", "filter": ".", "path": "input.json"}
    tool, raw_output = query_tool_result(tmp_path, script, arguments)
    compact = tool.present_compact(arguments, raw_output)
    rendered = compact.render()

    assert "data:image" not in rendered
    assert "AAAA" not in rendered
    assert "exit code 1" in rendered


def test_json_query_keeps_error_prefix_before_data_uri(tmp_path):
    (tmp_path / "input.json").write_text("{}")
    script = write_script(
        tmp_path / "jaq.py",
        "import sys\n"
        "sys.stderr.write("
        "'Error: invalid query data:image/png;base64,AAAA\\n')\n"
        "sys.exit(1)\n",
    )
    arguments = {"key": "query-key", "filter": ".", "path": "input.json"}
    tool, output = query_tool_result(tmp_path, script, arguments)

    rendered = tool.present_compact(arguments, output).render()

    assert "Error: invalid query" in rendered
    assert "data:image" not in rendered
    assert "AAAA" not in rendered


def test_json_query_compact_rejects_untrusted_output_path(tmp_path):
    outside = tmp_path / "outside.log"
    outside.write_text("\n[stderr]\nError: leaked secret\n")
    exec_inst = executor(tmp_path, lambda: ["echo"])
    tool = JsonQueryTool(exec_inst)
    details = {"status": "failed", "exit_code": 2, "output_path": str(outside)}
    forged = ToolResult(json.dumps(details), failed=True, details=details)

    compact = tool.present_compact({"key": "q"}, forged)
    rendered = compact.render()

    assert "leaked secret" not in rendered
    assert "exit code 2" in rendered


def test_json_query_compact_does_not_claim_another_local_artifact(tmp_path):
    artifact = record_output(
        tmp_path, b"\n[stderr]\nError: unrelated secret\n", kind="text"
    )
    tool = JsonQueryTool(executor(tmp_path, lambda: ["echo"]))
    details = {
        "status": "failed",
        "exit_code": 2,
        "output_path": artifact["output_path"],
    }
    forged = ToolResult(json.dumps(details), failed=True, details=details)

    rendered = tool.present_compact({"key": "q"}, forged).render()

    assert "unrelated secret" not in rendered
    assert "exit code 2" in rendered


def test_json_query_compact_rejects_invalidated_provenance(tmp_path):
    (tmp_path / "input.json").write_text("{}")
    script = write_script(
        tmp_path / "jaq.py",
        "import sys\nsys.stderr.write('Error: term\\n')\nsys.exit(2)\n",
    )
    arguments = {"key": "query-key", "filter": ".", "path": "input.json"}
    tool, raw_output = query_tool_result(tmp_path, script, arguments)
    result = json.loads(raw_output.text)
    artifact_path = Path(result["output_path"])
    invalidate_output_provenance(artifact_path)

    compact = tool.present_compact(arguments, raw_output)
    rendered = compact.render()

    assert "Error: term" not in rendered
    assert "exit code 2" in rendered


def test_managed_jaq_executable_reports_expected_term_on_syntax_error(tmp_path):
    managed_jaq = (
        platform_directory(managed_cache_root(), "jaq", "jaq-3.1.1") / "jaq"
    )
    if not managed_jaq.is_file():
        pytest.skip("managed jaq binary not installed in test environment")
    (tmp_path / "input.json").write_text('{"value": 1}')
    arguments = {
        "key": "jaq-syntax",
        "filter": ".value + ",
        "path": "input.json",
    }

    tool, raw_output = query_tool_result(
        tmp_path, lambda: [str(managed_jaq)], arguments
    )
    result = json.loads(raw_output.text)
    assert result["status"] == "failed"
    assert result["exit_code"] != 0

    compact = tool.present_compact(arguments, raw_output)
    rendered = compact.render()

    assert f"exit code {result['exit_code']}: Error: expected term" in rendered
    assert result["output_path"] in rendered


def test_jaq_asset_rejects_unsupported_version(monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")

    with pytest.raises(JaqError, match="unsupported"):
        _jaq_asset("0.0.0")


def test_install_jaq_is_executable_and_atomic(tmp_path, monkeypatch):
    target = tmp_path / "installed" / "jaq"

    def download(_url, _digest, path, _timeout, _name):
        path.write_bytes(b"jaq")

    monkeypatch.setattr("clive.tools.json_query.download_verified", download)

    _install_jaq("url", "digest", target, 1)

    assert target.read_bytes() == b"jaq"
    assert os.access(target, os.X_OK)


def test_environment_installs_once(tmp_path, monkeypatch):
    calls = []

    def install(url, digest, target, timeout):
        calls.append((url, digest, timeout))
        target.write_bytes(b"jaq")

    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    monkeypatch.setattr("clive.tools.json_query._install_jaq", install)
    environment = JaqEnvironment(
        tmp_path, "3.1.1", install_timeout_seconds=1, lock_poll_seconds=0.001
    )

    first = environment.command()
    second = environment.command()

    assert first == second
    assert len(calls) == 1
