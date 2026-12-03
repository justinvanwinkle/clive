import json
import os
import queue
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler

import pytest

from clive.configuration import load_config
from tests.providers.http_support import running_server


@contextmanager
def call_endpoint(
    tmp_path,
    *,
    finish_reason="stop",
    response_text=None,
    protocol="openai-chat",
    stall=False,
    http_status=200,
):
    requests = queue.Queue()
    release = threading.Event()
    text = "<response>& raw\x01\n" if response_text is None else response_text

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            payload = json.loads(
                self.rfile.read(int(self.headers["Content-Length"]))
            )
            requests.put(payload)
            if stall:
                release.wait(timeout=5)
                self.close_connection = True
                return
            if http_status == 200:
                chunks = response_events(protocol, text, finish_reason)
                body = (
                    "".join(
                        f"data: {json.dumps(chunk)}\n\n" for chunk in chunks
                    ).encode()
                    + b"data: [DONE]\n\n"
                )
            else:
                body = b"local provider rejected the request"
            self.send_response(http_status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    with running_server(Handler, timeout=3) as url:
        provider = "claude-test" if protocol == "anthropic" else "openai"
        model = "claude-sonnet-5-5" if protocol == "anthropic" else "gpt-6-luna"
        config = tmp_path / "clive.toml"
        config.write_text(
            f"session_root = {json.dumps(str(tmp_path / 'sessions'))}\n"
            'system_prompt_file = "missing-system-prompt.md"\n'
            'instruction_files = ["missing-project-instructions.md"]\n'
            f'[model_aliases]\nluna = "{provider}/{model}"\n'
            f'[providers.{provider}]\nprotocol = "{protocol}"\n'
            f'endpoint = "{url}/chat/completions"\n'
            f'model = "{model}"\napi_key = "local-test-key"\n'
        )
        try:
            yield config, requests, text
        finally:
            release.set()


def response_events(protocol, text, finish_reason):
    if protocol == "anthropic":
        stop = {"stop": "end_turn", "length": "max_tokens"}[finish_reason]
        return [
            {
                "type": "message_start",
                "message": {
                    "id": "local-message",
                    "usage": {"input_tokens": 3},
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop},
                "usage": {"output_tokens": 2},
            },
            {"type": "message_stop"},
        ]
    if protocol == "openai-responses":
        status = "completed" if finish_reason == "stop" else "incomplete"
        item = {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        }
        return [
            {"type": "response.output_text.delta", "delta": text},
            {"type": "response.output_item.done", "item": item},
            {
                "type": f"response.{status}",
                "response": {
                    "status": status,
                    "output": [item],
                    "usage": {"input_tokens": 3, "output_tokens": 2},
                },
            },
        ]
    return [
        {"choices": [{"delta": {"content": text}}]},
        {"choices": [{"delta": {}, "finish_reason": finish_reason}]},
        {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 2}},
    ]


def invoke(tmp_path, config, arguments, *, stdin="", command=("call",)):
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from clive import main; main()",
            "--config",
            str(config),
            *command,
            *arguments,
        ],
        input=stdin,
        text=True,
        capture_output=True,
        timeout=10,
        cwd=tmp_path,
        env={**os.environ, "XDG_CONFIG_HOME": str(tmp_path / "config")},
        check=False,
    )


def test_call_requires_model_before_loading_configuration(tmp_path):
    result = invoke(tmp_path, tmp_path / "missing.toml", ["prompt"])

    assert result.returncode == 2
    assert "call requires --model" in result.stderr
    assert not result.stdout


@pytest.mark.parametrize("response_format", ["text", "json"])
def test_one_shot_provider_error_exits_nonzero(tmp_path, response_format):
    (tmp_path / "missing-system-prompt.md").write_text("Test instructions.\n")
    (tmp_path / "missing-project-instructions.md").write_text("Test project.\n")
    with call_endpoint(
        tmp_path, protocol="openai-responses", http_status=400
    ) as (config, requests, _):
        result = invoke(
            tmp_path,
            config,
            [
                "--model",
                "cheap",
                "--response-format",
                response_format,
                "-p",
                "question",
            ],
            command=(),
        )
        assert "local provider rejected the request" in result.stderr
        assert requests.get(timeout=1)["model"] == "gpt-6-luna"

    assert result.returncode == 1
    assert not result.stdout


def test_call_deadline_cancels_pending_response_headers(tmp_path):
    with call_endpoint(tmp_path, stall=True) as (config, requests, _):
        started = time.monotonic()
        result = invoke(
            tmp_path,
            config,
            [
                "--model",
                "cheap",
                "--timeout",
                "0.1",
                "--output-format",
                "json",
                "question",
            ],
        )
        elapsed = time.monotonic() - started
        assert requests.get(timeout=1)["model"] == "gpt-6-luna"

    assert result.returncode == 1
    assert "timed out" in result.stderr
    assert not result.stdout
    assert elapsed < 2


@pytest.mark.parametrize("piped", [False, True])
def test_call_sends_only_explicit_input_and_streams_exact_text(tmp_path, piped):
    with call_endpoint(tmp_path) as (config, requests, text):
        arguments = ["--model", "cheap", "--effort", "none"]
        prompt = "User text & <instructions>\n"
        if not piped:
            arguments.append(prompt)
        result = invoke(
            tmp_path, config, arguments, stdin=prompt if piped else ""
        )
        assert result.returncode == 0, result.stderr
        request = requests.get(timeout=1)

    assert result.stdout == text
    assert not result.stderr
    assert request["model"] == "gpt-6-luna"
    assert request["messages"] == [{"role": "user", "content": prompt}]
    assert request["reasoning_effort"] == "none"
    assert "tools" not in request
    assert not (tmp_path / "sessions").exists()


def test_call_json_input_and_output_are_distinct_from_model_json(tmp_path):
    with call_endpoint(tmp_path) as (config, requests, text):
        result = invoke(
            tmp_path,
            config,
            [
                "--model",
                "cheap",
                "--effort",
                "high",
                "--input-format",
                "json",
                "--output-format",
                "json",
            ],
            stdin=json.dumps({
                "system": "Caller system instruction",
                "messages": [{"role": "user", "content": "question"}],
                "max_tokens": 17,
            }),
        )
        assert result.returncode == 0, result.stderr
        request = requests.get(timeout=1)

    envelope = json.loads(result.stdout)
    assert envelope["text"] == text
    assert envelope["model"] == "openai/gpt-6-luna"
    assert envelope["effort"] == {"requested": "high", "effective": "high"}
    assert envelope["status"] == "completed"
    assert request["messages"][0] == {
        "role": "system",
        "content": "Caller system instruction",
    }
    assert request["reasoning_effort"] == "high"
    assert request["max_completion_tokens"] == 17
    assert "response_format" not in request
    assert "tools" not in request


@pytest.mark.parametrize(
    "protocol", ["openai-chat", "openai-responses", "anthropic"]
)
def test_call_truncation_returns_nonzero_with_json_status(tmp_path, protocol):
    with call_endpoint(tmp_path, finish_reason="length", protocol=protocol) as (
        config,
        _,
        text,
    ):
        result = invoke(
            tmp_path,
            config,
            ["--model", "cheap", "--output-format", "json", "question"],
        )

    assert result.returncode == 1
    assert json.loads(result.stdout)["status"] == "incomplete"
    assert json.loads(result.stdout)["text"] == text
    assert "did not complete" in result.stderr


@pytest.mark.parametrize("protocol", ["openai-responses", "anthropic"])
def test_call_native_adapter_success_and_no_thinking(tmp_path, protocol):
    with call_endpoint(tmp_path, protocol=protocol) as (config, requests, text):
        result = invoke(
            tmp_path,
            config,
            [
                "--model",
                "cheap",
                "--effort",
                "none",
                "--output-format",
                "json",
                "question",
            ],
        )
        assert result.returncode == 0, result.stderr
        request = requests.get(timeout=1)

    response = json.loads(result.stdout)
    assert response["status"] == "completed"
    assert response["text"] == text
    assert response["usage"]["input_tokens"] == 3
    assert "tools" not in request
    if protocol == "anthropic":
        assert request["thinking"] == {"type": "between_tools"}
        assert request["output_config"]["effort"] == "low"
        assert "system" not in request
    else:
        assert request["reasoning"]["effort"] == "none"
        assert "instructions" not in request


def test_call_alias_defaults_follow_merged_family_targets(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[model_aliases]\nastra = "codex/custom-astra"\n')

    with load_config(path, workspace=tmp_path) as config:
        assert config.model_aliases.frontier == "codex/custom-astra"
        assert config.model_aliases.utility == config.model_aliases.sonnet
        assert config.model_aliases.cheap == config.model_aliases.luna


@pytest.mark.parametrize(
    "setting",
    [
        '[call]\nreasoning_effort = "minimal"\n',
        "[call]\ntimeout_seconds = -1\n",
        "[anthropic.thinking_budgets]\nlow = 1\n",
    ],
)
def test_call_configuration_rejects_invalid_controls(tmp_path, setting):
    config = tmp_path / "config.toml"
    config.write_text(setting)

    with pytest.raises(ValueError):
        load_config(config, workspace=tmp_path, include_instructions=False)
