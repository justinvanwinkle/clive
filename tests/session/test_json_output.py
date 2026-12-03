import io
import json
import sys
from contextlib import closing
from textwrap import dedent

import pytest

from clive.configuration import load_config
from clive.editing.undo import UndoManager
from clive.input_history import InputHistory
from clive.response_format import JsonResponse
from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.loop import AiSession
from clive.session.loop import run_session
from clive.session.loop import SessionTimeouts
from clive.session.ownership import ResourceOwner
from clive.tools.server import ToolClient
from clive.tools.stderr import StderrTool
from clive.worker_thread import Shutdown
from tests.tool_server import make_builtin_server


class FakeAuth:
    is_authenticated = True
    billing_mode = None


class JsonModel:
    supports_cache_upgrade = False
    provider = "test"
    model = "test"
    supports_ephemeral_tail = False

    def __init__(self, text, error=None):
        self.auth = FakeAuth()
        self.text = text
        self.error = error
        self.formats = []

    def stream_response(
        self,
        items,
        tools=None,
        cancel=None,
        response_format=None,
        *,
        instructions=None,
    ):
        del items, tools, cancel, instructions
        self.formats.append(response_format)
        yield {"type": "text", "text": self.text[:2]}
        if self.error is not None:
            raise self.error
        yield {"type": "text", "text": self.text[2:]}
        yield {"type": "content_end"}
        return {
            "outcome": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "phase": "final",
                    "content": [{"type": "output_text", "text": self.text}],
                }
            ],
            "usage": {
                "input_tokens": 1,
                "output_tokens": 1,
                "input_tokens_details": {"cached_tokens": 0},
            },
        }


def run_json(
    tmp_path,
    model,
    response,
    diagnostic_output,
    *,
    tool_client=None,
    show_process=False,
):
    with closing(ResourceOwner()) as session_owner:
        config_path = tmp_path / "clive.toml"
        config_path.write_text("")
        with load_config(config_path, workspace=tmp_path) as config:
            with Shutdown() as shutdown:
                history = ConversationHistory(
                    HistoryStore(tmp_path / "history")
                )
                run_session(
                    io.StringIO(),
                    io.BytesIO(),
                    io.StringIO(),
                    tmp_path,
                    ai_sessions=[
                        AiSession(
                            "primary",
                            model,
                            history,
                            primary=True,
                            tool_client=tool_client,
                            owner=session_owner,
                        )
                    ],
                    quiet=True,
                    color=False,
                    initial_prompt="answer",
                    show_process=show_process,
                    max_shell_output_bytes=1000,
                    max_background_jobs=1,
                    timeouts=SessionTimeouts.from_config(config.timeouts),
                    shutdown=shutdown,
                    output=diagnostic_output,
                    response_format=response,
                    input_history=InputHistory(),
                )
                history.close()


def test_one_shot_json_uses_api_format_and_does_not_render_final(tmp_path):
    model = JsonModel('{"answer": "<&>"}')
    response = JsonResponse()
    diagnostics = io.StringIO()
    run_json(tmp_path, model, response, diagnostics)
    output = io.StringIO()
    response.publish(output)
    assert json.loads(output.getvalue()) == {"answer": "<&>"}
    assert model.formats == [{"type": "json_object"}]
    assert "answer" not in diagnostics.getvalue()


@pytest.mark.parametrize("text", ['{"unfinished":', "not JSON"])
def test_invalid_one_shot_json_propagates_failure(tmp_path, text):
    with pytest.raises(ValueError):
        run_json(tmp_path, JsonModel(text), JsonResponse(), io.StringIO())


def test_one_shot_provider_failure_is_not_swallowed(tmp_path):
    with pytest.raises(RuntimeError, match="stream broke"):
        run_json(
            tmp_path,
            JsonModel("{}", RuntimeError("stream broke")),
            JsonResponse(),
            io.StringIO(),
        )


class JsonUpdateModel(JsonModel):
    def __init__(self, update_path, text='{"answer": "done"}'):
        super().__init__(text)
        self._update_path = update_path

    def stream_response(
        self,
        items,
        tools=None,
        cancel=None,
        response_format=None,
        *,
        instructions=None,
    ):
        if not self.formats:
            assert tools is not None
            assert any(tool["name"] == "stderr" for tool in tools)
            self.formats.append(response_format)
            yield from ()
            return {
                "outcome": "tool_calls",
                "output": [
                    {
                        "type": "function_call",
                        "name": "stderr",
                        "call_id": "update-call",
                        "arguments": json.dumps({
                            "text": "Checking <&> café",
                            "key": "update",
                            "expect": {"expected_bytes": 1000},
                        }),
                    }
                ],
                "usage": {
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "input_tokens_details": {"cached_tokens": 0},
                },
            }
        # Read through another descriptor while the writer is still open.
        assert self._update_path.read_text() == "Checking <&> café\n"
        result = next(
            item
            for item in items
            if item.get("type") == "function_call_output"
            and item["call_id"] == "update-call"
        )
        assert json.loads(result["output"])["status"] == "ok"
        return (
            yield from super().stream_response(
                items,
                tools=tools,
                cancel=cancel,
                response_format=response_format,
                instructions=instructions,
            )
        )


def run_update(
    tmp_path, response, output, *, show_process=False, text='{"answer": "done"}'
):
    update_path = tmp_path / "stderr"
    model = JsonUpdateModel(update_path, text)
    with update_path.open("w", encoding="utf-8") as stream:
        server = make_builtin_server(
            tmp_path,
            UndoManager(tmp_path / "undo"),
            extra_tools=(StderrTool(stream),),
        )
        tool_client = ToolClient(server)
        try:
            run_json(
                tmp_path,
                model,
                response,
                output,
                tool_client=tool_client,
                show_process=show_process,
            )
        finally:
            tool_client.close()
    return model


@pytest.mark.parametrize("show_process", [False, True])
@pytest.mark.parametrize(
    "schema",
    [
        None,
        {
            "type": "object",
            "properties": {"answer": {"type": "string"}},
            "required": ["answer"],
            "additionalProperties": False,
        },
    ],
)
def test_stderr_update_is_flushed_before_final_json_without_stdout_leak(
    tmp_path, schema, show_process
):
    response = JsonResponse(schema)
    model = run_update(
        tmp_path, response, io.StringIO(), show_process=show_process
    )
    final_output = io.StringIO()
    response.publish(final_output)
    assert json.loads(final_output.getvalue()) == {"answer": "done"}
    assert "Checking" not in final_output.getvalue()
    assert model.formats == [response.api_format, response.api_format]


def test_stderr_update_is_flushed_before_final_text_without_response_leak(
    tmp_path,
):
    final_output = io.StringIO()
    model = run_update(
        tmp_path, None, final_output, text="Completed orchard analysis."
    )
    assert "Completed orchard analysis." in final_output.getvalue()
    assert "Checking" not in final_output.getvalue()
    assert model.formats == [None, None]


_WAIT_FOR_GATE = dedent("""\
    import pathlib
    import sys
    import time

    gate = pathlib.Path(sys.argv[1])
    deadline = time.monotonic() + 5
    while not gate.exists() and time.monotonic() < deadline:
        time.sleep(0.005)
    print(42)
""")


class JsonBackgroundAndCommentaryRetentionModel(JsonModel):
    def __init__(self, gate_path, text='{"answer": "from-background"}'):
        super().__init__(text)
        self._gate_path = gate_path
        self._round = 0

    def stream_response(
        self,
        items,
        tools=None,
        cancel=None,
        response_format=None,
        *,
        instructions=None,
    ):
        self._round += 1
        if self._round == 1:
            self.formats.append(response_format)
            yield from ()
            return {
                "outcome": "tool_calls",
                "output": [
                    {
                        "type": "function_call",
                        "name": "run",
                        "call_id": "bg-start",
                        "arguments": json.dumps({
                            "command": [
                                sys.executable,
                                "-c",
                                _WAIT_FOR_GATE,
                                str(self._gate_path),
                            ],
                            "background": True,
                            "expect": {
                                "expected_bytes": 1000,
                                "expected_time": 5,
                            },
                        }),
                    }
                ],
                "usage": {
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "input_tokens_details": {"cached_tokens": 0},
                },
            }
        if self._round == 2:
            self.formats.append(response_format)
            yield from ()
            # Background job is still running while this request is built;
            # release the gate as the intermediate turn yields to wait.
            self._gate_path.write_text("go")
            return {
                "outcome": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "phase": "final_answer",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Waiting for background job.",
                            }
                        ],
                    }
                ],
                "usage": {
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "input_tokens_details": {"cached_tokens": 0},
                },
            }
        if self._round == 3:
            self.formats.append(response_format)
            yield from ()
            bg_output = next(
                json.loads(item["output"])
                for item in items
                if item.get("type") == "function_call_output"
                and item["call_id"] == "bg-start"
            )
            return {
                "outcome": "tool_calls",
                "output": [
                    {
                        "type": "function_call",
                        "name": "ack",
                        "call_id": "bg-ack",
                        "arguments": json.dumps({
                            "ids": [bg_output["id"]],
                            "expect": {"expected_bytes": 1000},
                        }),
                    }
                ],
                "usage": {
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "input_tokens_details": {"cached_tokens": 0},
                },
            }
        if self._round == 4:
            self.formats.append(response_format)
            yield from ()
            # Responses API emits commentary alongside tool_result_retention;
            # structured mode must continue to the final_answer round.
            return {
                "outcome": "tool_calls",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "phase": "commentary",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Retaining results before JSON answer.",
                            }
                        ],
                    },
                    {
                        "type": "function_call",
                        "name": "tool_result_retention",
                        "call_id": "ret-call",
                        "arguments": json.dumps({
                            "call_id": "bg-start",
                            "disposition": "keep",
                            "expect": {"expected_bytes": 1000},
                        }),
                    },
                ],
                "usage": {
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "input_tokens_details": {"cached_tokens": 0},
                },
            }
        return (
            yield from super().stream_response(
                items,
                tools=tools,
                cancel=cancel,
                response_format=response_format,
                instructions=instructions,
            )
        )


def test_one_shot_json_waits_for_background_and_commentary_retention(tmp_path):
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
        "additionalProperties": False,
    }
    response = JsonResponse(schema)
    model = JsonBackgroundAndCommentaryRetentionModel(tmp_path / "gate")
    diagnostics = io.StringIO()
    server = make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    tool_client = ToolClient(server)
    try:
        run_json(
            tmp_path, model, response, diagnostics, tool_client=tool_client
        )
    finally:
        tool_client.close()
    final_output = io.StringIO()
    response.publish(final_output)
    assert json.loads(final_output.getvalue()) == {"answer": "from-background"}
    assert "Waiting for background job." not in diagnostics.getvalue()
    assert model.formats == [
        response.api_format,
        None,
        response.api_format,
        response.api_format,
        response.api_format,
    ]
