import io
import json
import sys
import threading
from contextlib import closing
from contextlib import contextmanager
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from clive.claude_resources import Skill
from clive.claude_resources import SkillTool
from clive.constants import REJECTED_TOOL_RESULT_KEY
from clive.directories import DirectoryState
from clive.editing.undo import UndoManager
from clive.input_history import InputHistory
from clive.models import ModelsTool
from clive.paths import managed_cache_root
from clive.providers.anthropic import Anthropic
from clive.providers.general import GeneralProvider
from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.loop import AiSession
from clive.session.loop import run_session
from clive.session.loop import SessionTimeouts
from clive.session.ownership import ResourceOwner
from clive.terminal.screen import TerminalScreen
from clive.tools.json_query import JaqEnvironment
from clive.tools.server import ToolClient
from clive.worker_thread import Shutdown
from tests.providers.http_support import http_transport
from tests.tool_server import make_builtin_server


class TestAuth:
    is_authenticated = True
    billing_mode = None

    def valid_api_key(self):
        return "test-key"

    def request_headers(self):
        return {"x-api-key": "test-key"}


class Headers:
    def as_dict(self):
        return {}


def _event_stream(events):
    return b"".join(
        f"data: {json.dumps(event)}\n\n".encode() for event in events
    )


def _openai_response(item):
    completed = {
        "type": "response.completed",
        "response": {
            "id": "response-test",
            "output": [item],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        },
    }
    return _event_stream((
        {"type": "response.output_item.done", "item": item},
        completed,
    ))


def _anthropic_response(block, stop_reason):
    return _event_stream((
        {
            "type": "message_start",
            "message": {"id": "message-test", "usage": {"input_tokens": 1}},
        },
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason},
            "usage": {"output_tokens": 1},
        },
        {"type": "message_stop"},
    ))


def _tool_response(protocol, call_id, name, arguments):
    if protocol == "openai":
        return _openai_response({
            "type": "function_call",
            "call_id": call_id,
            "name": name,
            "arguments": json.dumps(arguments),
        })
    return _anthropic_response(
        {"type": "tool_use", "id": call_id, "name": name, "input": arguments},
        "tool_use",
    )


def _final_response(protocol):
    text = "<response>done</response>"
    if protocol == "openai":
        return _openai_response({
            "type": "message",
            "role": "assistant",
            "phase": "final",
            "content": [{"type": "output_text", "text": text}],
        })
    return _anthropic_response({"type": "text", "text": text}, "end_turn")


def _walk(value):
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def _tool_output(payload):
    types = []
    outputs = []
    for value in _walk(payload):
        if not isinstance(value, dict):
            continue
        if isinstance(value.get("type"), str):
            types.append(value["type"])
        if value.get("type") == "function_call_output":
            outputs.append(value["output"])
        if value.get("type") == "tool_result":
            outputs.append(value["content"])
    if outputs:
        return outputs[-1]
    message = f"provider did not receive a tool result; types={types}"
    raise AssertionError(message)


@contextmanager
def ai_server(protocol, plans):
    requests = []
    failures = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            payload = json.loads(self.rfile.read(length))
            requests.append(payload)
            if len(requests) == 1:
                offered = {tool["name"] for tool in payload["tools"]}
                assert {plan[0] for plan in plans} <= offered
            else:
                check = plans[len(requests) - 2][2]
                try:
                    if check is not None:
                        check(_tool_output(payload))
                except Exception as error:
                    plan_name = plans[len(requests) - 2][0]
                    message = f"{plan_name} result check failed: {error}"
                    failures.append(AssertionError(message))
            next_index = len(requests) - 1
            if next_index < len(plans):
                name, raw_arguments, _ = plans[next_index]
                arguments = (
                    raw_arguments()
                    if callable(raw_arguments)
                    else raw_arguments
                )
                call_id = f"call-{next_index + 1}"
                body = _tool_response(protocol, call_id, name, arguments)
            else:
                body = _final_response(protocol)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    try:
        path = "responses" if protocol == "openai" else "messages"
        endpoint = f"http://127.0.0.1:{server.server_port}/{path}"
        yield endpoint
        assert len(requests) == len(plans) + 1
        if failures:
            raise failures[0]
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def _model(protocol, endpoint):
    if protocol == "openai":
        config = {
            "protocol": "openai-responses",
            "endpoint": endpoint,
            "model": "test-model",
            "reasoning_effort": "medium",
            "headers": Headers(),
        }
        return GeneralProvider(
            TestAuth(),
            config,
            "test prompt",
            provider="openai",
            retry_delays_seconds=(0,),
            timeout_seconds=5,
            transport_options=http_transport(),
        )
    return Anthropic(
        TestAuth(),
        {"endpoint": endpoint, "model": "test-model", "max_tokens": 4096},
        "test prompt",
        api_version="test",
        retry_delays_seconds=(0,),
        timeout_seconds=5,
        transport_options=http_transport(),
    )


def _tool_client(root, screen, extra_tools=()):
    skill_path = root / ".claude" / "skills" / "test" / "SKILL.md"
    skill = Skill(
        "test-skill",
        "A test skill.",
        "real skill body",
        skill_path,
        source="claude-compat",
    )
    jaq = JaqEnvironment(
        managed_cache_root(),
        "3.1.1",
        install_timeout_seconds=30,
        lock_poll_seconds=0.01,
    )
    server = make_builtin_server(
        root,
        UndoManager(root / "session" / "undo"),
        root / "session",
        shell_timeout_seconds=1,
        max_shell_output_bytes=500000,
        json_query_command=jaq.command,
        json_query_timeout_seconds=5,
        max_read_bytes=500000,
        ripgrep_command=lambda: ["rg"],
        ripgrep_timeout_seconds=5,
        max_ripgrep_output_bytes=500000,
        terminal_screen=screen,
        extra_tools=(SkillTool({skill.name: skill}), *extra_tools),
    )
    return ToolClient(server)


def _run(root, model, tool_client, screen, monkeypatch):
    with (
        Shutdown() as session_shutdown,
        closing(ResourceOwner()) as session_owner,
    ):
        session = root / "session"
        session.mkdir(exist_ok=True)
        history = ConversationHistory(
            HistoryStore(session / "conversation.jsonl")
        )
        monkeypatch.setattr(sys, "stdin", io.StringIO("test\n"))
        output = io.StringIO()
        with (
            model,
            (session / "prefix.log").open("w+b") as prefix,
            redirect_stdout(output),
        ):
            run_session(
                io.StringIO(),
                prefix,
                io.StringIO(),
                session,
                quiet=True,
                color=False,
                max_tool_rounds=50,
                max_shell_output_bytes=500000,
                max_background_jobs=4,
                terminal_screen=screen,
                git_root=root,
                ai_sessions=[
                    AiSession(
                        "primary",
                        model,
                        history,
                        primary=True,
                        tool_client=tool_client,
                        directory_state=DirectoryState(root),
                        owner=session_owner,
                    )
                ],
                timeouts=SessionTimeouts(
                    thread_shutdown_seconds=1, cache_upgrade_seconds=None
                ),
                shutdown=session_shutdown,
                input_history=InputHistory(),
            )
        history.close()
        return output.getvalue()


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_ai_calls_models_tool_through_provider_wire(
    protocol, tmp_path, monkeypatch
):
    def listing(provider, *, all, cancel):
        assert not cancel.is_cancelled
        assert provider == "codex"
        return (["codex/gpt-4o"] if all else []) + ["codex/gpt-6-astra"]

    def check_default(output):
        assert json.loads(output) == {"models": ["codex/gpt-6-astra"]}

    def check_all(output):
        assert json.loads(output) == {
            "models": ["codex/gpt-4o", "codex/gpt-6-astra"]
        }

    arguments = {
        "key": "models-list",
        "provider": "codex",
        "expect": {"expected_lines": 100},
    }
    plans = [
        ("models", arguments, check_default),
        ("models", {**arguments, "all": True}, check_all),
        ("models", {**arguments, "all": "false"}, _explicit_error),
    ]
    with ai_server(protocol, plans) as endpoint:
        output = _run(
            tmp_path,
            _model(protocol, endpoint),
            _tool_client(tmp_path, None, (ModelsTool(listing),)),
            None,
            monkeypatch,
        )
    assert "codex/gpt-6-astra" in output
    transcript = (tmp_path / "session" / "prefix.log").read_text()
    assert '<call name="models">' in transcript
    assert '<call name="run">' not in transcript


def _contains(text):
    def check(output):
        assert text in output

    return check


def _json_output(output):
    value = json.loads(output)
    assert isinstance(value, dict)
    return value


def _fs_plans():
    patch = "*** Begin Patch\n*** Add File: made.txt\n+needle\n*** End Patch"
    operations = [
        ({"key": "patch", "op": "patch", "document": patch}, "applied"),
        ({"key": "read", "op": "read", "path": "made.txt"}, "needle"),
        ({"key": "glob", "op": "glob", "pattern": "*.txt"}, '"made.txt"'),
        (
            {"key": "diagnostics", "op": "diagnostics", "path": "made.txt"},
            "diagnostics",
        ),
        ({"key": "undo", "op": "undo", "of": "patch"}, "reverted"),
    ]
    return [
        (
            "fs",
            {
                "ops": [operation],
                "expect": {"expected_lines": 100},
                "key": f"fs-{operation['key']}",
            },
            _contains(expected),
        )
        for operation, expected in operations
    ]


def _run_expectation():
    return {"expected_bytes": 10000, "expected_time": 10}


def _plans():
    selected_job = {"id": "set-by-ps-result"}

    def active_job(output):
        jobs = _json_output(output)["jobs"]
        assert len(jobs) == 1
        assert jobs[0]["name"] == "run"
        assert jobs[0]["status"] == "running"
        selected_job["id"] = jobs[0]["id"]

    def killed_job(output):
        result = _json_output(output)
        assert result == {"killed": [selected_job["id"]], "unknown": []}

    def unknown_ack(output):
        assert _json_output(output) == {
            "acknowledged": [],
            "unknown": ["missing-job"],
        }

    def successful_command(output):
        assert _json_output(output)["status"] == "ok"

    def short_command(output):
        assert "command works" in output
        successful_command(output)

    def raw_command(output):
        result = _json_output(output)
        assert result["status"] == "ok"
        assert Path(result["output_path"]).read_bytes() == (
            b"stdout-\x1b[31mred\x1b[0m\nstderr\n"
        )

    def failed_command(output):
        result = _json_output(output)
        assert result["status"] == "failed"
        assert result["exit_code"] == 7
        assert result["output"] == "failure details\n"

    def timed_out_command(output):
        result = _json_output(output)
        assert result["status"] == "timeout"

    return [
        (
            "run",
            {
                "command": [
                    sys.executable,
                    "-c",
                    (
                        "from pathlib import Path; "
                        "Path('command.txt').write_text('command works\\n'); "
                        "print('command works')"
                    ),
                ],
                "expect": _run_expectation(),
                "key": "run-call",
            },
            short_command,
        ),
        (
            "fs",
            {
                "ops": [
                    {
                        "key": "command-effect",
                        "op": "read",
                        "path": "command.txt",
                    }
                ],
                "expect": {"expected_lines": 10},
                "key": "fs-command-effect",
            },
            _contains("command works"),
        ),
        (
            "run",
            {
                "command": [
                    sys.executable,
                    "-c",
                    (
                        "import os; "
                        "os.write(1, b'stdout-\\x1b[31mred\\x1b[0m\\n'); "
                        "os.write(2, b'stderr\\n')"
                    ),
                ],
                "expect": _run_expectation(),
                "key": "raw-run",
            },
            raw_command,
        ),
        (
            "run",
            {
                "command": [
                    sys.executable,
                    "-c",
                    "print('failure details'); raise SystemExit(7)",
                ],
                "expect": _run_expectation(),
                "key": "failed-run",
            },
            failed_command,
        ),
        (
            "run",
            {
                "command": [
                    sys.executable,
                    "-c",
                    "from pathlib import Path; Path('cwd.txt').touch()",
                ],
                "cwd": "working",
                "expect": _run_expectation(),
                "key": "cwd-run",
            },
            successful_command,
        ),
        (
            "fs",
            {
                "ops": [
                    {
                        "key": "cwd-effect",
                        "op": "read",
                        "path": "working/cwd.txt",
                    }
                ],
                "expect": {"expected_lines": 10},
                "key": "fs-cwd-effect",
            },
            _contains("cwd.txt"),
        ),
        (
            "run",
            {
                "command": [sys.executable, "-c", "import time; time.sleep(5)"],
                "expect": _run_expectation(),
                "key": "timeout-run",
            },
            timed_out_command,
        ),
        *_fs_plans(),
        (
            "json_query",
            {
                "filter": ".value",
                "path": "data.json",
                "expect": {"expected_lines": 10},
                "key": "json-call",
            },
            successful_command,
        ),
        (
            "ripgrep",
            {
                "pattern": "search target",
                "paths": ["search.txt"],
                "expect": {"expected_lines": 10},
                "key": "rg-call",
            },
            _contains("search target"),
        ),
        (
            "read_screen",
            {"expect": {"expected_lines": 100}, "key": "screen-call"},
            _contains("screen target"),
        ),
        (
            "tty_info",
            {"expect": {"expected_lines": 100}, "key": "tty-call"},
            _contains("encoding"),
        ),
        (
            "skill",
            {
                "name": "test-skill",
                "expect": {"expected_lines": 20},
                "key": "skill-call",
            },
            _contains("real skill body"),
        ),
        (
            "run",
            {
                "command": [sys.executable, "-c", "import time; time.sleep(5)"],
                "expect": {"expected_bytes": 1000, "expected_time": 60},
                "key": "background-run",
                "background": True,
            },
            _contains("running"),
        ),
        (
            "ps",
            {"key": "list-jobs", "expect": {"expected_bytes": 10000}},
            active_job,
        ),
        (
            "kill",
            {
                "key": "stop-jobs",
                "job": "run",
                "expect": {"expected_bytes": 10000},
            },
            killed_job,
        ),
        (
            "ack",
            {
                "key": "ack-jobs",
                "ids": ["missing-job"],
                "expect": {"expected_bytes": 10000},
            },
            unknown_ack,
        ),
        (
            "tool_result_retention",
            {
                "call_id": "call-11",
                "disposition": "keep",
                "expect": {"expected_bytes": 10000},
            },
            _contains("keep"),
        ),
    ]


def _invalid_calls():
    expectation = {"expected_lines": 10}
    return [
        (
            "fs",
            {
                "ops": [{"key": "bad", "op": "missing"}],
                "expect": expectation,
                "key": "invalid-fs",
            },
        ),
        (
            "run",
            {"command": [], "expect": _run_expectation(), "key": "invalid-run"},
        ),
        (
            "json_query",
            {"path": "data.json", "expect": expectation, "key": "invalid-json"},
        ),
        (
            "ripgrep",
            {"pattern": 1, "expect": expectation, "key": "invalid-ripgrep"},
        ),
        (
            "read_screen",
            {"x": 0, "expect": expectation, "key": "invalid-screen"},
        ),
        (
            "tty_info",
            {"extra": True, "expect": expectation, "key": "invalid-tty"},
        ),
        (
            "skill",
            {"name": "missing", "expect": expectation, "key": "invalid-skill"},
        ),
        ("ps", {"extra": True}),
        ("kill", {"job": ""}),
        ("ack", {"ids": []}),
        (
            "tool_result_retention",
            {"call_id": "missing", "disposition": "summarize"},
        ),
    ]


def _explicit_error(output):
    assert "error" in output.lower()
    details = json.loads(output)["tool_error_details"]
    assert details["tool"]
    assert details["input_schema"]["type"] == "object"
    assert isinstance(details["problems"], list)


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_invalid_wrapper_reports_original_nested_fields(
    protocol, tmp_path, monkeypatch
):
    def check_failure(output):
        details = json.loads(output)["tool_error_details"]
        paths = {problem["path"] for problem in details["problems"]}
        assert {"$.tool_uses[0].parameters", "$.tool_uses[0].typo"} <= paths

    plans = [
        (
            "multi_tool_use_parallel",
            {
                "tool_uses": [
                    {"recipient_name": "run", "parameters": [], "typo": 1}
                ]
            },
            check_failure,
        )
    ]
    with ai_server(protocol, plans) as endpoint:
        _run(
            tmp_path,
            _model(protocol, endpoint),
            _tool_client(tmp_path, None),
            None,
            monkeypatch,
        )


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_failed_fs_batch_retains_success_and_schema(
    protocol, tmp_path, monkeypatch
):
    def check_failure(output):
        result = json.loads(output)
        assert result["isError"] is True
        assert "applied" in result["result"]
        assert "duplicate key" in result["result"]
        assert result["tool_error_details"]["tool"] == "fs"

    patch = "*** Begin Patch\n*** Add File: kept.txt\n+kept\n*** End Patch"
    plans = [
        (
            "fs",
            {
                "key": "partial-batch",
                "ops": [
                    {"key": "same", "op": "patch", "document": patch},
                    {"key": "same", "op": "read", "path": "kept.txt"},
                ],
                "expect": {"expected_bytes": 10000},
            },
            check_failure,
        )
    ]
    with ai_server(protocol, plans) as endpoint:
        _run(
            tmp_path,
            _model(protocol, endpoint),
            _tool_client(tmp_path, None),
            None,
            monkeypatch,
        )
    assert (tmp_path / "kept.txt").read_text() == "kept\n"


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_builtin_failure_returns_schema_and_all_field_problems(
    protocol, tmp_path, monkeypatch
):
    def check_failure(output):
        result = json.loads(output)
        details = result["tool_error_details"]
        assert details["tool"] == "models"
        schema = details["input_schema"]
        assert schema["properties"]["all"]["type"] == "boolean"
        assert "expect" in schema["properties"]
        paths = {problem["path"] for problem in details["problems"]}
        assert {"$.all", "$.provider"} <= paths

    plans = [
        (
            "models",
            {
                "key": "bad-models",
                "all": "false",
                "provider": [],
                "expect": {"expected_bytes": 10000},
            },
            check_failure,
        )
    ]
    with ai_server(protocol, plans) as endpoint:
        _run(
            tmp_path,
            _model(protocol, endpoint),
            _tool_client(tmp_path, None, (ModelsTool(lambda **_: []),)),
            None,
            monkeypatch,
        )


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_fake_ai_drives_every_real_builtin_tool(
    protocol, tmp_path, monkeypatch
):
    (tmp_path / "data.json").write_text('{"value": 7}\n')
    (tmp_path / "search.txt").write_text("search target\n")
    (tmp_path / "working").mkdir()
    screen = TerminalScreen(io.StringIO())
    screen.feed(b"screen target")
    with ai_server(protocol, _plans()) as endpoint:
        model = _model(protocol, endpoint)
        output = _run(
            tmp_path, model, _tool_client(tmp_path, screen), screen, monkeypatch
        )
    assert "run: error:</span>" not in output
    assert not (tmp_path / "made.txt").exists()


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
@pytest.mark.parametrize(("name", "arguments"), _invalid_calls())
def test_fake_ai_receives_builtin_validation_error_and_session_recovers(
    protocol, name, arguments, tmp_path, monkeypatch
):
    (tmp_path / "data.json").write_text('{"value": 7}\n')
    (tmp_path / "working").mkdir()
    screen = TerminalScreen(io.StringIO())
    plans = [(name, arguments, _explicit_error)]
    with ai_server(protocol, plans) as endpoint:
        model = _model(protocol, endpoint)
        _run(
            tmp_path, model, _tool_client(tmp_path, screen), screen, monkeypatch
        )


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
@pytest.mark.parametrize(
    ("name", "domain"),
    [("ps", {}), ("kill", {"job": "missing"}), ("ack", {"ids": ["missing"]})],
)
@pytest.mark.parametrize("metadata", [{}, {"key": ""}, {"key": None}])
def test_job_control_rejects_invalid_keys_through_session(
    protocol, name, domain, metadata, tmp_path, monkeypatch
):
    screen = TerminalScreen(io.StringIO())
    plans = [(name, {**domain, **metadata}, _explicit_error)]
    with ai_server(protocol, plans) as endpoint:
        _run(
            tmp_path,
            _model(protocol, endpoint),
            _tool_client(tmp_path, screen),
            screen,
            monkeypatch,
        )


def _artifact_plans(state):
    def check_ok_command(output):
        result = _json_output(output)
        assert result["status"] == "ok"
        state["ok_path"] = result["output_path"]
        path = Path(result["output_path"])
        assert path.is_file()
        assert b"\x1b[32mOK-COLOR\x1b[0m" in path.read_bytes()

    def check_ok_read_rel(output):
        assert output.startswith("# fs")
        assert "## read_ok_rel" in output
        assert "OK-COLOR" in output
        assert "STDERR-COLOR" in output
        assert "\x1b[" not in output

    def check_second_command(output):
        result = _json_output(output)
        assert result["status"] == "ok"
        state["second_path"] = result["output_path"]

    def check_second_read_abs(output):
        assert "## read_second_abs" in output
        assert "SECOND-COMMAND-OUTPUT" in output

    def check_rejected_command(output):
        result = _json_output(output)
        assert REJECTED_TOOL_RESULT_KEY in result
        rejected = result[REJECTED_TOOL_RESULT_KEY]
        assert "expected_bytes" in rejected["exceeded"]
        state["rejected_file"] = rejected["output_file"]
        assert state["rejected_file"].startswith("command_outputs/")

    def check_rejected_read(output):
        assert "## read_rejected" in output
        assert "line-000" in output
        assert "line-149" in output

    def check_slice_read(output):
        assert "## read_slice" in output
        assert "line-009" in output
        assert "line-011" in output
        assert "line-000" not in output
        assert "line-149" not in output

    def check_failed_command(output):
        result = _json_output(output)
        assert REJECTED_TOOL_RESULT_KEY in result
        state["failed_file"] = result[REJECTED_TOOL_RESULT_KEY]["output_file"]

    def check_binary_command(output):
        result = _json_output(output)
        assert REJECTED_TOOL_RESULT_KEY in result
        state["binary_file"] = result[REJECTED_TOOL_RESULT_KEY]["output_file"]

    def check_batch_read(output):
        assert "## batch_failed" in output
        assert "fatal crash details" in output
        assert "## batch_bin" in output
        assert "prefix-\ufffd\ufffd\ufffd-suffix" in output
        assert "## batch_reg" in output
        assert "regular text content" in output

    def check_unchanged_read(output):
        assert "## read_again — unchanged" in output

    return [
        (
            "run",
            {
                "command": [
                    sys.executable,
                    "-c",
                    (
                        "import os; "
                        "os.write(1, b'\\x1b[32mOK-COLOR\\x1b[0m\\n'); "
                        "os.write(2, b'\\x1b[31mSTDERR-COLOR\\x1b[0m\\n')"
                    ),
                ],
                "expect": _run_expectation(),
                "key": "run-ok-cmd",
            },
            check_ok_command,
        ),
        (
            "fs",
            lambda: {
                "ops": [
                    {
                        "key": "read_ok_rel",
                        "op": "read",
                        "path": (
                            f"command_outputs/{Path(state['ok_path']).name}"
                        ),
                    }
                ],
                "expect": {"expected_lines": 50},
                "key": "fs-ok-rel",
            },
            check_ok_read_rel,
        ),
        (
            "run",
            {
                "command": [
                    sys.executable,
                    "-c",
                    "print('SECOND-COMMAND-OUTPUT')",
                ],
                "expect": _run_expectation(),
                "key": "run-second-cmd",
            },
            check_second_command,
        ),
        (
            "fs",
            lambda: {
                "ops": [
                    {
                        "key": "read_second_abs",
                        "op": "read",
                        "path": state["second_path"],
                    }
                ],
                "expect": {"expected_lines": 50},
                "key": "fs-second-abs",
            },
            check_second_read_abs,
        ),
        (
            "run",
            {
                "command": [
                    sys.executable,
                    "-c",
                    ("for i in range(150): print(f'line-{i:03d}: ' + 'x'*100)"),
                ],
                "expect": {"expected_bytes": 100, "expected_time": 10},
                "key": "run-rejected",
            },
            check_rejected_command,
        ),
        (
            "fs",
            lambda: {
                "ops": [
                    {
                        "key": "read_rejected",
                        "op": "read",
                        "path": state["rejected_file"],
                    }
                ],
                "expect": {"expected_lines": 200},
                "key": "fs-read-rejected",
            },
            check_rejected_read,
        ),
        (
            "fs",
            lambda: {
                "ops": [
                    {
                        "key": "read_slice",
                        "op": "read",
                        "path": state["rejected_file"],
                        "start_line": 10,
                        "end_line": 12,
                        "line_numbers": True,
                    }
                ],
                "expect": {"expected_lines": 100},
                "key": "fs-read-slice",
            },
            check_slice_read,
        ),
        (
            "run",
            {
                "command": [
                    sys.executable,
                    "-c",
                    (
                        "import sys; "
                        "sys.stderr.write("
                        "'fatal crash details\\n' + 'e'*10000"
                        ");"
                        "sys.exit(7)"
                    ),
                ],
                "expect": {"expected_bytes": 100, "expected_time": 10},
                "key": "run-failed",
            },
            check_failed_command,
        ),
        (
            "run",
            {
                "command": [
                    sys.executable,
                    "-c",
                    (
                        "import os; "
                        "os.write(1, b'prefix-\\xff\\xfe\\x80-suffix\\n' + "
                        "b'b'*10000)"
                    ),
                ],
                "expect": {"expected_bytes": 100, "expected_time": 10},
                "key": "run-binary",
            },
            check_binary_command,
        ),
        (
            "fs",
            lambda: {
                "ops": [
                    {
                        "key": "batch_failed",
                        "op": "read",
                        "path": state["failed_file"],
                    },
                    {
                        "key": "batch_bin",
                        "op": "read",
                        "path": state["binary_file"],
                    },
                    {"key": "batch_reg", "op": "read", "path": "regular.txt"},
                ],
                "expect": {"expected_lines": 200},
                "key": "fs-batch",
            },
            check_batch_read,
        ),
        (
            "fs",
            lambda: {
                "ops": [
                    {
                        "key": "read_again",
                        "op": "read",
                        "path": state["failed_file"],
                    }
                ],
                "expect": {"expected_lines": 50},
                "key": "fs-unchanged",
            },
            check_unchanged_read,
        ),
    ]


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_fake_ai_reads_command_output_artifacts_identically(
    protocol, tmp_path, monkeypatch
):
    (tmp_path / "regular.txt").write_text("regular text content\n")
    screen = TerminalScreen(io.StringIO())
    state = {}
    plans = _artifact_plans(state)
    with ai_server(protocol, plans) as endpoint:
        model = _model(protocol, endpoint)
        _run(
            tmp_path, model, _tool_client(tmp_path, screen), screen, monkeypatch
        )

    conversation_log = tmp_path / "session" / "conversation.jsonl"
    assert conversation_log.is_file()
    conversation_text = conversation_log.read_text(encoding="utf-8")
    assert "OK-COLOR" in conversation_text
    assert (
        "prefix-\\ufffd\\ufffd\\ufffd-suffix" in conversation_text
        or "prefix-\ufffd\ufffd\ufffd-suffix" in conversation_text
    )

    prefix_log = tmp_path / "session" / "prefix.log"
    assert prefix_log.is_file()
    prefix_text = prefix_log.read_text(encoding="utf-8")
    assert "OK-COLOR" in prefix_text


def _complex_tty_plans(state):
    def check_tty_command(output):
        result = _json_output(output)
        assert result["status"] == "ok"
        state["tty_path"] = result["output_path"]
        raw_bytes = Path(result["output_path"]).read_bytes()
        assert b"\x1b[33m" in raw_bytes
        assert b"50%" in raw_bytes
        assert b"\r" in raw_bytes

    def check_tty_read(output):
        assert output.startswith("# fs")
        assert "## read_complex_tty" in output
        assert "\x1b[" not in output
        assert "50%" not in output
        assert "RETRYING" not in output
        assert "==> Building clive-core" in output
        assert "Task 1: [====] DONE in 12ms" in output
        assert "Task 2: [====] DONE in 34ms" in output
        assert "Task 3: [====] DONE in 89ms" in output
        assert "Target  Arch    Status" in output
        assert "linux   x86_64  OK" in output
        assert "Note: right here" in output
        assert "Footer: Saved!" in output
        assert " SUCCESS  3 tasks finished." in output

    cmd_script = (
        "import os; "
        "out = ("
        "b'\\x1b]0;Compiling\\x07\\x1b[?25l' "
        "b'\\x1b[1;38;2;80;160;255m==> Building clive-core\\x1b[0m\\n' "
        "b'\\x1b[36mDocs: \\x1b]8;;https://clive.sh\\x1b\\\\clive.sh"
        "\\x1b]8;;\\x1b\\\\\\x1b[0m\\n' "
        "b'Task 1: [    ] init\\nTask 2: [    ] wait\\n"
        "Task 3: [    ] wait\\n' "
        "b'\\x1b[3A\\rTask 1: [\\x1b[33m==\\x1b[0m  ] 50%\\r' "
        "b'Task 1: [\\x1b[32m====\\x1b[0m] \\x1b[1;32mDONE\\x1b[0m in 12ms"
        "\\x1b[K\\n' "
        "b'Task 2: [\\x1b[33m==\\x1b[0m  ] 50%\\r' "
        "b'Task 2: [\\x1b[32m====\\x1b[0m] \\x1b[1;32mDONE\\x1b[0m in 34ms"
        "\\x1b[K\\n' "
        "b'Task 3: [\\x1b[31m==\\x1b[0m  ] \\x1b[31mFAILED\\x1b[0m\\x1b[K\\r' "
        "b'Task 3: [\\x1b[33m==\\x1b[0m  ] \\x1b[33mRETRYING\\x1b[0m"
        "\\x1b[K\\r' "
        "b'Task 3: [\\x1b[32m====\\x1b[0m] \\x1b[1;32mDONE\\x1b[0m in 89ms"
        "\\x1b[K\\n' "
        "b'Target\\tArch\\tStatus\\n' "
        "b'linux\\tx86_64\\t\\x1b[38;5;46mOK\\x1b[0m\\n' "
        "b'Note: wrx\\b\\bong text\\r\\x1b[6C\\x1b[5P\\x1b[6@right "
        "\\x1b[4Xhere\\n' "
        "b'Footer: \\x1b7Saving state...\\x1b8Saved!\\x1b[K\\n' "
        "b'\\x1b[?25h\\x1b[1;42;30m SUCCESS \\x1b[0m 3 tasks finished.\\n'"
        "); "
        "os.write(1, out)"
    )

    return [
        (
            "run",
            {
                "command": [sys.executable, "-c", cmd_script],
                "expect": _run_expectation(),
                "key": "run-tty-cmd",
            },
            check_tty_command,
        ),
        (
            "fs",
            lambda: {
                "ops": [
                    {
                        "key": "read_complex_tty",
                        "op": "read",
                        "path": (
                            f"command_outputs/{Path(state['tty_path']).name}"
                        ),
                    }
                ],
                "expect": {"expected_lines": 50},
                "key": "fs-tty-rel",
            },
            check_tty_read,
        ),
    ]


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_fake_ai_reads_complex_tty_command_output_identically(
    protocol, tmp_path, monkeypatch
):
    screen = TerminalScreen(io.StringIO())
    state = {}
    plans = _complex_tty_plans(state)
    with ai_server(protocol, plans) as endpoint:
        model = _model(protocol, endpoint)
        _run(
            tmp_path, model, _tool_client(tmp_path, screen), screen, monkeypatch
        )
