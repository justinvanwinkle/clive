import io
import json
import os
import queue
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

import pytest

from clive.constants import JSON_OUTPUT_PROTOCOL
from clive.ids import session_id
from clive.response_format import JsonResponse
from clive.response_format import load_response_format


def completed(text, *, outcome="completed"):
    return {
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "phase": "final",
                "content": [{"type": "output_text", "text": text}],
            }
        ],
        "outcome": outcome,
    }


def test_schema_implies_json_and_builds_provider_constraint(tmp_path):
    path = tmp_path / "schema.json"
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
        "additionalProperties": False,
    }
    path.write_text(json.dumps(schema))
    response = load_response_format(None, path)
    assert response.api_format == {
        "type": "json_schema",
        "name": "clive_response",
        "schema": schema,
        "strict": True,
    }


def test_default_and_explicit_text_keep_existing_output():
    assert load_response_format(None, None) is None
    assert load_response_format("text", None) is None
    assert load_response_format("json", None).api_format == {
        "type": "json_object"
    }


def test_text_and_schema_are_incompatible(tmp_path):
    with pytest.raises(ValueError, match="text"):
        load_response_format("text", tmp_path / "schema.json")


@pytest.mark.parametrize("text", ["[]", "false", "null", "NaN", "{} {}"])
def test_schema_must_be_one_strict_json_object(tmp_path, text):
    path = tmp_path / "schema.json"
    path.write_text(text)
    with pytest.raises(ValueError):
        load_response_format(None, path)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "{}{}",
        "NaN",
        "Infinity",
        '{"x": NaN}',
        "```json\n{}\n```",
        "<response>{}</response>",
    ],
)
def test_invalid_final_output_is_not_repaired_or_published(text):
    response = JsonResponse()
    with pytest.raises(ValueError):
        response.capture(completed(text))


def test_latest_complete_result_is_published_once_without_coercion():
    response = JsonResponse()
    response.capture(completed('{"intermediate": true}'))
    response.capture(completed(' \n{"answer": "<&>", "n": 1e999}\n'))
    output = io.StringIO()
    response.publish(output)
    assert output.getvalue() == '{"answer": "<&>", "n": 1e999}\n'


@pytest.mark.parametrize(
    "outcome", ["incomplete", "failed", "refused", "tool_calls"]
)
def test_noncompleted_response_never_publishes_even_valid_json(outcome):
    with pytest.raises(ValueError):
        JsonResponse().capture(completed("{}", outcome=outcome))


def test_missing_final_does_not_fall_back_to_empty_object():
    with pytest.raises(ValueError, match="final"):
        JsonResponse().publish(io.StringIO())


def test_json_prompt_replaces_only_output_protocol():
    before = "Keep tool behavior unchanged.\n\n"
    after = "## Session Context\nKeep session context unchanged.\n"
    source = (
        before
        + "## Output Protocol\nUse the original output format.\n\n"
        + after
    )
    prompt = JsonResponse().system_prompt(source)
    assert prompt == before + JSON_OUTPUT_PROTOCOL + after


def test_custom_prompt_without_protocol_is_preserved():
    prompt = JsonResponse().system_prompt("Keep the answer concise.")
    assert prompt.startswith("Keep the answer concise.")
    assert "JSON" in prompt


class JsonCliServer(ThreadingHTTPServer):
    def __init__(self, text, finish_reason, tools, stream_event):
        super().__init__(("127.0.0.1", 0), JsonCliHandler)
        self.text = text
        self.finish_reason = finish_reason
        self.tools = tools
        self.stream_event = stream_event
        self.requests = queue.Queue()


class JsonCliHandler(BaseHTTPRequestHandler):
    server: JsonCliServer

    def log_message(self, format, *args):
        pass

    def do_POST(self):
        request = json.loads(
            self.rfile.read(int(self.headers["Content-Length"]))
        )
        self.server.requests.put(request)
        had_tool = any(
            message["role"] == "tool" for message in request["messages"]
        )
        if self.server.tools and not had_tool:
            delta = {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "run-test",
                        "type": "function",
                        "function": {
                            "name": "run",
                            "arguments": json.dumps({
                                "key": "raw",
                                "command": [
                                    sys.executable,
                                    "-c",
                                    (
                                        "import os; "
                                        "os.write(1, b'\\x1b[31mred\\x1b[0m')"
                                    ),
                                ],
                                "expect": {
                                    "expected_bytes": 1000,
                                    "expected_time": 2,
                                },
                            }),
                        },
                    }
                ]
            }
            finish = "tool_calls"
        else:
            delta = {"content": self.server.text}
            finish = self.server.finish_reason
        event = {"choices": [{"delta": delta, "finish_reason": finish}]}
        if self.server.stream_event is not None:
            event = self.server.stream_event
        data = "data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data.encode())))
        self.end_headers()
        self.wfile.write(data.encode())


@contextmanager
def cli_endpoint(
    tmp_path, text, finish_reason="stop", *, tools=False, stream_event=None
):
    server = JsonCliServer(text, finish_reason, tools, stream_event)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    config = tmp_path / "cli.toml"
    config.write_text(
        'provider = "test"\nsession_root = "sessions"\n'
        "instruction_files = []\n"
        f"[tools]\nenabled = {str(tools).lower()}\n"
        "[compaction]\nenabled = false\n"
        '[models]\ncatalog_url = "https://127.0.0.1:1/catalog"\n'
        "request_timeout_seconds = 1\n"
        '[providers.test]\nprotocol = "openai-chat"\n'
        f'endpoint = "http://127.0.0.1:{server.server_port}/chat"\n'
        'model = "test"\napi_key_env = ["CLIVE_SCHEMA_TEST_KEY"]\n'
    )
    try:
        yield config, server
    finally:
        server.shutdown()
        thread.join(2)
        server.server_close()


def invoke_cli(tmp_path, config, *arguments):
    environment = {
        **os.environ,
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path),
        "XDG_DATA_HOME": str(tmp_path),
        "CLIVE_SCHEMA_TEST_KEY": "test-key",
    }
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from clive import main; main()",
            "--config",
            str(config),
            *arguments,
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        timeout=10,
        check=False,
    )


@pytest.mark.parametrize("verbose", [False, True])
def test_cli_schema_uses_api_and_has_json_only_stdout(tmp_path, verbose):
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
        "additionalProperties": False,
    }
    path = tmp_path / "response.json"
    path.write_text(json.dumps(schema))
    with cli_endpoint(tmp_path, '{"answer": "<&>"}') as (config, server):
        args = ["-p", "answer", "--response-schema", str(path)]
        if verbose:
            args.append("-v")
        result = invoke_cli(tmp_path, config, *args)
        assert result.returncode == 0, result.stderr
        assert result.stdout == b'{"answer": "<&>"}\n'
        request = server.requests.get_nowait()
        assert request["response_format"] == {
            "type": "json_schema",
            "json_schema": {
                "name": "clive_response",
                "schema": schema,
                "strict": True,
            },
        }
        assert (
            "Write each response as plain Markdown"
            not in (request["messages"][0]["content"])
        )


@pytest.mark.parametrize(
    ("text", "finish"), [("not JSON", "stop"), ("{}", "length"), ("", "stop")]
)
def test_cli_structured_failure_has_no_stdout(tmp_path, text, finish):
    with cli_endpoint(tmp_path, text, finish) as (config, _server):
        result = invoke_cli(
            tmp_path, config, "-p", "answer", "--response-format", "json"
        )
        assert result.returncode != 0
        assert result.stdout == b""
        assert result.stderr


def test_cli_protocol_failure_preserves_traceback_on_stderr(tmp_path):
    # A malformed tool delta reaches the real provider parser, without
    # replacing application functions or contacting an external provider.
    event = {"choices": [{"delta": {"tool_calls": [{"id": "missing-index"}]}}]}
    with cli_endpoint(tmp_path, "", stream_event=event) as (config, _server):
        result = invoke_cli(
            tmp_path, config, "-p", "answer", "--response-format", "json"
        )
    assert result.stdout == b""
    assert b"Traceback (most recent call last)" in result.stderr
    assert b"ValueError: indexless tool call requires" in result.stderr
    assert b"usage:" not in result.stderr
    assert result.returncode == 1


def test_cli_verbose_tools_preserve_raw_artifacts_and_single_json(tmp_path):
    with cli_endpoint(tmp_path, '{"answer": "done"}', tools=True) as (
        config,
        server,
    ):
        result = invoke_cli(
            tmp_path, config, "-p", "answer", "--response-format", "json", "-v"
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == b'{"answer": "done"}\n'
        assert b"[command output: command_outputs/" in result.stderr
        assert b"\x1b[" not in result.stderr
        artifacts = (tmp_path / "sessions").glob("*/command_outputs/*.log")
        assert any(
            path.read_bytes() == b"\x1b[31mred\x1b[0m" for path in artifacts
        )
        requests = [server.requests.get_nowait(), server.requests.get_nowait()]
        assert all(
            item["response_format"] == {"type": "json_object"}
            for item in requests
        )


def test_cli_reopens_completed_tool_round_without_executing_it_again(tmp_path):
    with cli_endpoint(tmp_path, "done", tools=True) as (config, server):
        first = invoke_cli(tmp_path, config, "-p", "first question")
        assert first.returncode == 0, first.stderr
        (session,) = (tmp_path / "sessions").iterdir()
        _, completed = (server.requests.get_nowait() for _ in range(2))
        original = next(
            message
            for message in completed["messages"]
            if message["role"] == "tool"
        )
        artifacts = set((session / "command_outputs").glob("*.log"))
        assert artifacts

        code = session_id(session.name)
        assert code is not None
        second = invoke_cli(
            tmp_path, config, "--resume", code, "-p", "second question"
        )
        assert second.returncode == 0, second.stderr
        resumed = server.requests.get_nowait()
        assert original in resumed["messages"]
        assert resumed["messages"][-1]["content"] == (
            "<user>second question</user>"
        )
        assert server.requests.empty()
        assert set((session / "command_outputs").glob("*.log")) == artifacts


@pytest.mark.parametrize(
    "arguments",
    [
        ["--response-format", "json"],
        ["--response-schema", "missing.json"],
        ["-p", "answer", "--response-format", "text", "--response-schema", "x"],
    ],
)
def test_cli_rejects_invalid_response_options_without_dispatch(
    tmp_path, arguments
):
    with cli_endpoint(tmp_path, "{}") as (config, server):
        result = invoke_cli(tmp_path, config, *arguments)
        assert result.returncode != 0
        assert result.stdout == b""
        assert server.requests.empty()
