import io
import json
import queue
import threading
from contextlib import contextmanager
from copy import deepcopy
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer

import pytest

from clive.app import _create_model_client
from clive.directories import DirectoryState
from clive.session.background import BackgroundWork
from clive.session.loop import _run_agent
from clive.session.subagents import SubagentTool
from clive.session.usage import UsageLedger
from clive.worker_thread import Shutdown
from tests.mcp_support import live_arguments
from tests.mcp_support import mcp_arguments
from tests.test_subagent_resources import call_arguments
from tests.test_subagent_resources import local_mcp
from tests.test_subagent_resources import resource_config
from tests.test_subagent_resources import resources_for
from tests.tool_server import execute_tool
from tests.tool_server import run_tool


def model_events(protocol, *, final, suffix, tool, arguments):
    text = "<response>MCP result received.</response>"
    if protocol == "openai-chat":
        delta = (
            {"content": text}
            if final
            else {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": f"child-call{suffix}",
                        "type": "function",
                        "function": {
                            "name": tool,
                            "arguments": json.dumps(arguments),
                        },
                    }
                ]
            }
        )
        return [
            {
                "choices": [{"delta": delta}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            }
        ]
    if protocol == "openai-responses":
        item = (
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            }
            if final
            else {
                "type": "function_call",
                "call_id": f"child-call{suffix}",
                "name": tool,
                "arguments": json.dumps(arguments),
            }
        )
        events = (
            [{"type": "response.output_text.delta", "delta": text}]
            if final
            else []
        )
        return [
            *events,
            {"type": "response.output_item.done", "item": item},
            {
                "type": "response.completed",
                "response": {
                    "id": "response",
                    "output": [item],
                    "usage": {"input_tokens": 12, "output_tokens": 3},
                },
            },
        ]
    block = (
        {"type": "text", "text": text}
        if final
        else {
            "type": "tool_use",
            "id": f"child-call{suffix}",
            "name": tool,
            "input": arguments,
        }
    )
    return [
        {
            "type": "message_start",
            "message": {"id": "message", "usage": {"input_tokens": 12}},
        },
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "message_delta", "usage": {"output_tokens": 3}},
        {"type": "message_stop"},
    ]


@contextmanager
def scripted_model(protocol, revision):
    requests = queue.Queue()
    bodies = queue.Queue()
    for index, final in enumerate((False, True, False, True)):
        suffix = "" if index < 2 else "-2"
        events = model_events(
            protocol,
            final=final,
            suffix=suffix,
            tool="mcp_call",
            arguments=mcp_arguments(
                "local",
                "identify",
                revision,
                **call_arguments(f"child-mcp{suffix}"),
            ),
        )
        body = "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()
        if protocol == "openai-chat":
            body += b"data: [DONE]\n\n"
        bodies.put(body)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(
                self.rfile.read(int(self.headers["Content-Length"]))
            )
            requests.put(request)
            try:
                body = bodies.get_nowait()
            except queue.Empty:
                self.send_error(400, "Unexpected additional model request")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 2
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/model", requests
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()
        assert not thread.is_alive()


def parent_history():
    items = [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Parent evidence and request."}
            ],
        },
        {
            "type": "reasoning",
            "encrypted_content": "opaque-vendor-state",
            "summary": [{"type": "summary_text", "text": "Public summary."}],
        },
    ]
    items.extend(
        {
            "type": "function_call",
            "call_id": name,
            "name": "fs",
            "arguments": "{}",
        }
        for name in ("vendor/one", "vendor/two")
    )
    items.extend(
        {"type": "function_call_output", "call_id": name, "output": value}
        for name, value in (
            ("vendor/one", "historical-one"),
            ("vendor/two", "historical-two"),
        )
    )
    return items


def assert_history_pairs(protocol, payload):
    history = payload.get("input", payload.get("messages"))
    assert "opaque-vendor-state" not in json.dumps(history)
    assert "encrypted_content" not in json.dumps(history)
    assert "Parent evidence and request." in json.dumps(history)
    assert "Public summary." in json.dumps(history)
    if protocol == "openai-chat":
        declarations = [item for item in history if "tool_calls" in item]
        assert len(declarations) == 1
        calls = declarations[0]["tool_calls"]
        results = [item for item in history if item["role"] == "tool"]
        assert len(calls) == 2
        assert [item["id"] for item in calls] == [
            item["tool_call_id"] for item in results
        ]
        assert [item["content"] for item in results] == [
            "historical-one",
            "historical-two",
        ]
    elif protocol == "anthropic":
        blocks = [block for item in history for block in item["content"]]
        calls = [block for block in blocks if block["type"] == "tool_use"]
        results = [block for block in blocks if block["type"] == "tool_result"]
        assert len(calls) == 2
        assert [item["id"] for item in calls] == [
            item["tool_use_id"] for item in results
        ]
        assert [item["content"] for item in results] == [
            "historical-one",
            "historical-two",
        ]
    else:
        calls = [i for i in history if i.get("type") == "function_call"]
        results = [
            i for i in history if i.get("type") == "function_call_output"
        ]
        assert len(calls) == 2
        assert [item["call_id"] for item in calls] == [
            item["call_id"] for item in results
        ]
        assert [item["output"] for item in results] == [
            "historical-one",
            "historical-two",
        ]


@pytest.mark.parametrize(
    "protocol", ["openai-chat", "openai-responses", "anthropic"]
)
def test_cross_provider_child_runs_mcp_through_real_wire_adapters(
    tmp_path, protocol
):
    key = tmp_path / "key"
    key.write_text("test-key")
    completed = threading.Event()
    history = parent_history()
    original = deepcopy(history)
    with Shutdown() as shutdown, local_mcp(tmp_path, shutdown) as external:
        arguments = live_arguments(external, "local", "identify")
        with scripted_model(protocol, arguments["revision"]) as (
            endpoint,
            requests,
        ):
            config = resource_config(
                tmp_path,
                (
                    f'[providers.target]\nprotocol = "{protocol}"\n'
                    f'endpoint = "{endpoint}"\nmodel = "unused-default"\n'
                    f'api_key_file = "{key}"\n'
                ),
            )
            resources = resources_for(config, shutdown, external)
            identified = run_tool(
                external, "mcp_call", call_arguments("parent", **arguments)
            )
            assert not identified.failed
            pid = identified.text
            ledger = UsageLedger(tmp_path / "meta.jsonl", io.StringIO())
            background = BackgroundWork(
                tmp_path,
                shutdown,
                shutdown_timeout_seconds=2,
                max_jobs=2,
                notify=lambda _name: completed.set(),
            )
            with _create_model_client(
                config,
                provider=config.provider,
                model=None,
                prompt_cache_key=None,
                owner=None,
                recorder=None,
            ) as parent:
                parent_model = parent.model
                tool = SubagentTool(
                    resources,
                    background,
                    "parent",
                    tmp_path,
                    _run_agent,
                    ledger,
                    directory_state=DirectoryState(tmp_path),
                )
                tool.capture(parent, history)
                accepted = json.loads(
                    execute_tool(
                        tool,
                        {
                            "task": "Identify the MCP process.",
                            "model": "target/org/child",
                            "key": "delegate",
                        },
                    ).text
                )
                assert completed.wait(5)
                state = json.loads(
                    (tmp_path / accepted["output_file"]).read_text()
                )
                assert state["status"] == "success", state
                completed.clear()
                task = "Identify it again using the prior evidence."
                resumed = json.loads(
                    execute_tool(
                        tool,
                        {
                            "task": task,
                            "agent_id": accepted["agent_id"],
                            "key": "followup",
                        },
                    ).text
                )
                assert completed.wait(5)
                followup = json.loads(
                    (tmp_path / resumed["output_file"]).read_text()
                )
                assert followup["status"] == "success", followup
                assert followup["turn"] == 2
                assert followup["agent_id"] == state["agent_id"]
                tool.close()
                assert parent.provider == "codex"
                assert parent.model == parent_model
            assert (
                run_tool(
                    external, "mcp_call", call_arguments("after", **arguments)
                ).text
                == pid
            )
            assert ledger.totals("parent")["input_tokens"] == 0
            assert ledger.totals(None)["input_tokens"] == 48

    assert history == original
    assert state["provider"] == "target"
    assert state["model"] == "org/child"
    assert state["result"] == "<response>MCP result received.</response>"
    first, second = requests.get_nowait(), requests.get_nowait()
    third, fourth = requests.get_nowait(), requests.get_nowait()
    assert requests.empty()
    assert "MCP result received." in json.dumps(third)
    assert "Identify it again using the prior evidence." in json.dumps(third)
    assert third["model"] == fourth["model"] == "org/child"
    assert_history_pairs(protocol, first)
    definitions = [item.get("function", item) for item in first["tools"]]
    names = {item["name"] for item in definitions}
    assert {"fs", "run", "mcp_help", "mcp_call", "mcp_status"} <= names
    assert "local_identify" not in names
    assert not {"subagent", "ps", "kill", "ack"} & names
    for item in definitions:
        schema = item.get("parameters", item.get("input_schema", {}))
        assert "background" not in schema.get("properties", {})
    assert first["model"] == second["model"] == "org/child"
    for payload, expected in ((second, [pid]), (fourth, [pid, pid])):
        if protocol == "openai-responses":
            outputs = [
                item["output"]
                for item in payload["input"]
                if item.get("type") == "function_call_output"
                and item["call_id"].startswith("child-call")
            ]
        elif protocol == "openai-chat":
            outputs = [
                item["content"]
                for item in payload["messages"]
                if item.get("tool_call_id", "").startswith("child-call")
            ]
        else:
            outputs = [
                block["content"]
                for item in payload["messages"]
                for block in item["content"]
                if block.get("tool_use_id", "").startswith("child-call")
            ]
        assert outputs == expected
