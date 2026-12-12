import io
import json
import queue
import threading
from compression import zstd
from contextlib import closing
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer

import pytest

from clive.constants import AI_REGISTRY_FILENAME
from clive.input_history import InputHistory
from clive.providers.anthropic import Anthropic
from clive.providers.client import LLMClient
from clive.providers.codex import Codex
from clive.providers.http import Cancellation
from clive.session.conversation import ConversationHistory
from clive.session.history import message_item
from clive.session.journal import HistoryStore
from clive.session.loop import _run_session_loop
from clive.session.loop import AiSession
from clive.session.loop import SessionAis
from clive.session.loop import SessionTimeouts
from clive.terminal.output import PlainSessionOutput
from clive.tools.result import ToolResult
from clive.worker_thread import Shutdown
from tests.providers.http_support import http_transport
from tests.test_subagent_resources import call_arguments
from tests.test_subagent_wire import model_events
from tests.tool_server import TestToolClient


class WireCredentials:
    def __init__(self, access_token, account_id):
        self.access_token = access_token
        self.account_id = account_id


class LocalAuth:
    is_authenticated = True
    billing_mode = None

    def request_headers(self):
        return {"x-api-key": "local-test-key"}

    def valid_credentials(self):
        return WireCredentials(
            access_token="local-test-key", account_id="local-account"
        )


class EvidenceTools(TestToolClient):
    def entries(self):
        return [
            self.entry({
                "type": "function",
                "name": "local_identify",
                "parameters": {"type": "object", "properties": {}},
            })
        ]

    def invoke(self, name, fields, inputs, cancel, output_path):
        assert name == "local_identify"
        return ToolResult.from_details({"evidence": inputs.key})


@contextmanager
def switching_server(provider):
    requests = queue.Queue()
    bodies = queue.Queue()
    protocol = "anthropic" if provider == "anthropic" else "openai-responses"
    for final in (False, True):
        events = model_events(
            protocol,
            final=final,
            suffix=f"-{provider}",
            tool="local_identify",
            arguments=call_arguments(f"child-mcp-{provider}"),
        )
        bodies.put(
            b"".join(
                f"data: {json.dumps(event)}\n\n".encode() for event in events
            )
        )

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "zstd":
                body = zstd.decompress(body)
            requests.put(json.loads(body))
            try:
                response = bodies.get_nowait()
            except queue.Empty:
                self.send_error(400, "Unexpected model request")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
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


def local_model(provider, model, endpoint):
    common = {
        "endpoint": endpoint,
        "model": model,
        "reasoning_effort": "low",
        "max_tokens": 4096,
        "originator": "clive-test",
        "responses_beta": "response-test",
    }
    options = {
        "retry_delays_seconds": (0,),
        "timeout_seconds": 2,
        "transport_options": http_transport(),
    }
    if provider == "anthropic":
        implementation = Anthropic(
            LocalAuth(),
            common,
            "Shared instructions",
            api_version="test",
            **options,
        )
    else:
        implementation = Codex(
            LocalAuth(), common, "Shared instructions", "test-cache", **options
        )
    return LLMClient(
        implementation,
        lambda: ("original", "replacement"),
        fork=lambda model, _key: local_model(provider, model, endpoint),
        context_window=lambda _provider, _model: 128_000,
        effort_options=lambda _model: ("low",),
    )


def tool_pairs(provider, payload):
    if provider == "codex":
        calls = [
            item["call_id"]
            for item in payload["input"]
            if item.get("type") == "function_call"
        ]
        results = [
            (item["call_id"], item["output"])
            for item in payload["input"]
            if item.get("type") == "function_call_output"
        ]
    else:
        blocks = [
            block for item in payload["messages"] for block in item["content"]
        ]
        calls = [b["id"] for b in blocks if b["type"] == "tool_use"]
        results = [
            (b["tool_use_id"], b["content"])
            for b in blocks
            if b["type"] == "tool_result"
        ]
    assert calls == [call_id for call_id, _output in results]
    return dict(results)


@pytest.mark.parametrize(
    ("source", "target", "suffix", "service_tier"),
    [
        ("anthropic", "codex", "", None),
        ("codex", "anthropic", "", None),
        ("anthropic", "anthropic", "", None),
        ("codex", "codex", "", None),
        ("codex", "codex", "@fast", "priority"),
        ("codex", "codex", "@ultrafast", "ultrafast"),
    ],
)
def test_model_command_keeps_provider_and_completes_next_wire_turn(
    session_owner, tmp_path, source, target, suffix, service_tier
):
    path = tmp_path / "conversation.jsonl"
    output = io.StringIO()
    meta = io.StringIO()
    (tmp_path / AI_REGISTRY_FILENAME).write_text(
        json.dumps([
            {
                "name": "primary",
                "provider": source,
                "model": "original",
                "file": "conversation.jsonl",
                "primary": True,
            }
        ])
    )
    with (
        switching_server(source) as (source_endpoint, source_requests),
        Shutdown() as shutdown,
        closing(ConversationHistory(HistoryStore(path))) as history,
        local_model(source, "original", source_endpoint) as original,
    ):
        history.append(message_item("user", "Preserve the original evidence."))
        if source == "codex":
            history.append({
                "type": "reasoning",
                "encrypted_content": "source-only-opaque-state",
                "summary": [
                    {"type": "summary_text", "text": "Useful summary."}
                ],
            })
        else:
            history.append(message_item("assistant", "Useful summary."))
        history.append({
            "type": "function_call",
            "call_id": "historical-call",
            "name": "local_identify",
            "arguments": "{}",
        })
        history.append({
            "type": "function_call_output",
            "call_id": "historical-call",
            "output": "Historical result.",
        })

        tools = EvidenceTools()
        lines = iter((
            f"/model {target}/replacement{suffix}",
            "Continue with the earlier evidence.",
            "/exit",
        ))
        with (
            closing(
                AiSession(
                    "primary",
                    original,
                    history,
                    primary=True,
                    tool_client=tools,
                    owner=session_owner,
                )
            ) as ai,
            (tmp_path / "prefix.log").open("w+b") as prefix,
        ):
            _run_session_loop(
                io.StringIO(),
                prefix,
                meta,
                tmp_path,
                ais=SessionAis([ai]),
                input_history=InputHistory(),
                quiet=True,
                color=False,
                pygments_style=None,
                max_shell_output_bytes=10000,
                max_background_jobs=2,
                read_line=lambda _prompt: next(lines),
                timeouts=SessionTimeouts(
                    thread_shutdown_seconds=2, cache_upgrade_seconds=None
                ),
                shutdown=shutdown,
                show_process=False,
                output=PlainSessionOutput(output),
                shell_cancel=Cancellation(),
                cancel=Cancellation(),
                custom_commands={},
            )
            expected_model = (
                f"replacement{suffix}" if source == target else "original"
            )
            assert ai.model_client is original
            assert ai.model_client.provider == source
            assert ai.model_client.model == expected_model
            saved = history.items()

    source_first = source_requests.get_nowait()
    source_second = source_requests.get_nowait()
    assert source_requests.empty()
    wire_model = "replacement" if source == target else "original"
    for payload in (source_first, source_second):
        assert payload["model"] == wire_model
        if service_tier is None:
            assert "service_tier" not in payload
        else:
            assert payload["service_tier"] == service_tier
    assert tool_pairs(source, source_first) == {
        "historical-call": "Historical result."
    }
    source_evidence = {
        "historical-call": "Historical result.",
        f"child-call-{source}": json.dumps({"evidence": f"child-mcp-{source}"}),
    }
    assert tool_pairs(source, source_second) == source_evidence
    sent_text = json.dumps(
        source_first["input"] if source == "codex" else source_first["messages"]
    )
    assert "Preserve the original evidence." in sent_text
    assert "Useful summary." in sent_text
    if source == "codex":
        assert "source-only-opaque-state" in sent_text
    registry = json.loads((tmp_path / AI_REGISTRY_FILENAME).read_text())
    assert registry[0]["provider"] == source
    assert registry[0]["model"] == expected_model
    events = [
        json.loads(line)["usage_event"] for line in meta.getvalue().splitlines()
    ]
    assert [event["provider"] for event in events] == [source, source]
    assert ("cannot switch provider" in output.getvalue()) == (source != target)
    assert "failed" not in output.getvalue(), output.getvalue()
    assert output.getvalue().count("MCP result received.") == 1
    with closing(ConversationHistory(HistoryStore(path))) as restored:
        assert restored.items() == saved
        assert restored.find_output(f"child-call-{source}")[1] is not None
