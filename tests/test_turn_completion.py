import json
import queue
from compression import zstd

import pytest

from tests.providers.http_support import QuietHandler
from tests.providers.http_support import running_server
from tests.providers.test_provider_response_format import event
from tests.test_response_format import invoke_cli

CONFIG = """\
provider = "test"
session_root = "sessions"
instruction_files = []
[compaction]
enabled = false
[models]
catalog_url = "https://127.0.0.1:1/catalog"
request_timeout_seconds = 1
[providers.test]
protocol = "openai-responses"
endpoint = "{url}/responses"
model = "test"
api_key_env = ["CLIVE_SCHEMA_TEST_KEY"]
"""


def message(*parts, phase=None):
    item = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": part} for part in parts],
    }
    if phase is not None:
        item["phase"] = phase
    return item


def update(key):
    return {
        "type": "function_call",
        "name": "stderr",
        "call_id": key,
        "arguments": json.dumps({
            "key": key,
            "text": f"sent-{key}",
            "expect": {"expected_bytes": 1000},
        }),
    }


def retain(key):
    return {
        "type": "function_call",
        "name": "tool_result_retention",
        "call_id": f"keep-{key}",
        "arguments": json.dumps({
            "call_id": key,
            "disposition": "keep",
            "expect": {"expected_bytes": 1000},
        }),
    }


def stream(output, status="completed"):
    body = bytearray()
    for item in output:
        for part in item.get("content", ()):
            body.extend(
                event({
                    "type": "response.output_text.delta",
                    "delta": part["text"],
                })
            )
        body.extend(event({"type": "response.output_item.done", "item": item}))
    body.extend(
        event({
            "type": f"response.{status}",
            "response": {
                "status": status,
                "output": output,
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        })
    )
    return bytes(body)


def run_rounds(tmp_path, *rounds, mode="json"):
    requests = queue.Queue()
    replies = queue.Queue()
    for body in rounds:
        replies.put(body)

    class Handler(QuietHandler):
        def do_POST(self):
            data = self.read_body()
            if self.headers.get("Content-Encoding") == "zstd":
                data = zstd.decompress(data)
            requests.put(json.loads(data))
            try:
                body = replies.get_nowait()
            except queue.Empty:
                self.send_error(400, "Unexpected provider round")
                return
            self.send_body(body, content_type="text/event-stream")

    with running_server(Handler, timeout=2) as url:
        config = tmp_path / "cli.toml"
        config.write_text(CONFIG.format(url=url))
        result = invoke_cli(
            tmp_path, config, "-p", "go", "--response-format", mode
        )
    assert requests.qsize() == len(rounds), result.stderr
    return result, [requests.get_nowait() for _ in rounds]


@pytest.mark.parametrize("phase", [None, "final", "final_answer"])
@pytest.mark.parametrize("mode", ["text", "json"])
def test_progress_replayed_but_only_answer_published(tmp_path, phase, mode):
    progress = message("Checking.", phase="commentary")
    answer = message('{"ok":true}', phase=phase)
    result, requests = run_rounds(
        tmp_path,
        stream([progress]),
        stream([message("Almost.", phase="commentary"), answer]),
        mode=mode,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == b'{"ok":true}'
    assert requests[1]["input"].count(progress) == 1


@pytest.mark.parametrize("first", ["progress", "retention"])
@pytest.mark.parametrize("second", ["progress", "retention"])
def test_consecutive_nonanswers_stop_without_publishing(
    tmp_path, first, second
):
    def nonanswer(kind, key):
        if kind == "progress":
            return stream([message('{"premature":true}', phase="commentary")])
        repeated = {**retain(key), "call_id": f"repeat-{key}"}
        return stream([repeated, message(" \t\n", phase="final_answer")])

    result, _ = run_rounds(
        tmp_path,
        stream([update("one"), update("two")]),
        stream([retain("one"), retain("two")]),
        nonanswer(first, "one"),
        nonanswer(second, "two"),
    )
    assert result.returncode != 0
    assert result.stdout == b""
    assert b"without a final response" in result.stderr


def test_distinct_retention_rounds_allow_json_answer(tmp_path):
    result, _ = run_rounds(
        tmp_path,
        stream([update("one"), update("two")]),
        stream([retain("one")]),
        stream([retain("two")]),
        stream([message('{"done":true}', phase="final_answer")]),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == b'{"done":true}'


@pytest.mark.parametrize("reverse", [False, True])
def test_mixed_tools_reset_retry_and_execute_once(tmp_path, reverse):
    calls = [retain("one"), update("two")]
    if reverse:
        calls.reverse()
    progress = message("Working.", phase="commentary")
    result, requests = run_rounds(
        tmp_path,
        stream([update("one")]),
        stream([progress]),
        stream([message('{"early":true}', phase="final_answer"), *calls]),
        stream([progress]),
        stream([retain("two"), progress, message('{"answer":"a', " ", 'b"}')]),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == b'{"answer":"a b"}\n'
    for key in ("one", "two"):
        assert result.stderr.count(f"sent-{key}".encode()) == 1
    results = [
        item["call_id"]
        for item in requests[-1]["input"]
        if item.get("type") == "function_call_output"
    ]
    assert sorted(results) == ["keep-one", "one", "two"]


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("not JSON", "completed"),
        ('{"ok":true}', "incomplete"),
        ("{} {}", "completed"),
    ],
)
def test_retention_cannot_publish_invalid_or_incomplete_json(
    tmp_path, text, status
):
    result, _ = run_rounds(
        tmp_path,
        stream([update("one")]),
        stream([message(text, phase="final_answer"), retain("one")], status),
    )
    assert result.returncode != 0
    assert result.stdout == b""


@pytest.mark.parametrize("mode", ["text", "json"])
@pytest.mark.parametrize("blank", [False, True])
def test_commentary_retention_waits_for_answer(tmp_path, mode, blank):
    output = [message("Still working.", phase="commentary"), retain("one")]
    if blank:
        output.append(message("\u2003\t", phase="final_answer"))
    result, requests = run_rounds(
        tmp_path,
        stream([update("one")]),
        stream(output),
        stream([message('{"done":true}', phase="final_answer")]),
        mode=mode,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == b'{"done":true}'
    assert result.stderr.count(b"sent-one") == 1
    assert any(
        item.get("type") == "function_call_output"
        and item["call_id"] == "keep-one"
        for item in requests[-1]["input"]
    )
