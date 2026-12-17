import io
import json
import re
import sys
import threading
from contextlib import closing
from contextlib import redirect_stdout
from types import SimpleNamespace
from xml.parsers import expat
from xml.sax.saxutils import unescape

import pytest

from clive.auth import NotAuthenticated
from clive.claude_resources import discover_claude_resources
from clive.claude_resources import PromptCommand
from clive.claude_resources import Skill
from clive.constants import COMMAND_HELP
from clive.constants import COMPACTION_PROMPT
from clive.constants import COMPACTION_SUMMARY_PREFIX
from clive.constants import HELP_LINES
from clive.constants import RETENTION_DECISION_MIN_TOKENS
from clive.constants import RETENTION_REQUIRED_FIELD
from clive.directories import DirectoryState
from clive.editing.undo import UndoManager
from clive.input_history import InputHistory
from clive.output_artifacts import record_output
from clive.providers.client import LLMClient
from clive.providers.http import Cancellation
from clive.providers.http import HttpError
from clive.quotas import QuotaObservation
from clive.quotas import QuotaResult
from clive.session.airc import AircChannel
from clive.session.compaction import estimate_tokens
from clive.session.exchange import consume_response
from clive.session.history import message_item
from clive.session.loop import _provider_limit_status
from clive.session.loop import _run_session_loop
from clive.session.loop import _triage_reminder
from clive.session.loop import _unknown_slash_command
from clive.session.loop import AiSession
from clive.session.loop import execute_line
from clive.session.loop import NewSessionRequested
from clive.session.loop import RestartRequested
from clive.session.loop import run_session
from clive.session.loop import SessionAis
from clive.session.loop import SessionTimeouts
from clive.session.loop import SessionWorker
from clive.session.rendering import replay_transcript
from clive.session.rendering import ResponsePresentation
from clive.terminal.input import TerminalSubmission
from clive.terminal.output import PlainSessionOutput
from clive.tools.arguments import split_tool_input
from clive.tools.clipboard import CopyTool
from clive.tools.clipboard import PasteTool
from clive.tools.mcp import CombinedToolClient
from clive.tools.result import ToolResult
from clive.tools.server import RunTool
from clive.tools.server import ToolClient
from clive.worker_thread import Shutdown
from tests.tool_server import make_builtin_server
from tests.tool_server import TestToolClient

TEST_USAGE = {
    "input_tokens": 1,
    "output_tokens": 1,
    "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
}


def conversation_items(request):
    """Separate authoritative call context from persisted conversation items."""
    first = request[0] if request else {}
    content = first.get("content", [])
    text = content[0].get("text", "") if content else ""
    if first.get("role") == "developer" and text.startswith(
        "Current agent directory context"
    ):
        return request[1:]
    return request


def test_anthropic_quota_headers_are_rendered_by_resource():
    lines = _provider_limit_status({
        "anthropic-ratelimit-input-tokens-limit": "40000",
        "anthropic-ratelimit-input-tokens-remaining": "12000",
        "anthropic-ratelimit-input-tokens-reset": "2026-08-28T03:00:00Z",
    })

    expected = (
        "  input-tokens quota: 12000 / 40000 remaining; "
        "reset 2026-08-28T03:00:00Z"
    )
    assert lines == (expected,)


def test_background_run_records_shell_command(tmp_path):
    command = ["python", "hello world", "line\nbreak"]
    template = RunTool(None)
    tool = template.from_dict(*split_tool_input(tmp_path, command=command))
    command[0] = "changed"

    assert isinstance(tool, RunTool)
    assert tool is not template
    assert tool.background_command() == (
        "python 'hello world' \"line\\nbreak\""
    )


def test_background_non_shell_tool_has_no_command_line(
    builtin_tool_client, tmp_path
):
    template = builtin_tool_client.find_tool("fs")
    call = template.from_dict(
        *split_tool_input(
            tmp_path, ops=[{"op": "read", "key": "example", "path": "a.txt"}]
        )
    )
    assert call.background_command() == ""


class FakeAuth:
    is_authenticated = True
    billing_mode = None


class FakeModel:
    supports_cache_upgrade = False
    context_window = 1048576
    output_token_limit = None
    auth = FakeAuth()
    provider = "codex"
    model = "test-model"
    reasoning_effort = None
    supports_ephemeral_tail = False

    def __init__(self, *responses, usage=TEST_USAGE, provider_limits=None):
        self._responses = iter(responses)
        self.inputs = []
        self._usage = usage
        self.provider_limits = dict(provider_limits or {})

    def model_names(self):
        return ()

    def compaction_client(self):
        return self

    def close(self):
        pass

    def _record_input(self, input_items, instructions):
        items = list(input_items)
        if instructions:
            items.insert(0, message_item("developer", instructions))
        self.inputs.append(json.loads(json.dumps(items)))

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        del tools, cancel
        self._record_input(input_items, instructions)
        deltas = next(self._responses)

        def stream():
            for text in deltas:
                yield {"type": "text", "text": text}
            yield {"type": "content_end"}
            return {
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "phase": "final",
                        "content": [
                            {"type": "output_text", "text": "".join(deltas)}
                        ],
                    }
                ],
                "usage": self._usage,
            }

        return stream()


class ConfigurableModel(FakeModel):
    reasoning_effort = "medium"

    def __init__(self, *responses, usage=TEST_USAGE):
        super().__init__(*responses, usage=usage)
        self.settings_used = []

    def set_model(self, model):
        self.model = model

    def set_reasoning_effort(self, effort):
        self.reasoning_effort = effort

    def supported_efforts(self):
        return ("none", "low", "medium", "high", "xhigh")

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        self.settings_used.append((self.model, self.reasoning_effort))
        return super().stream_response(
            input_items, tools=tools, cancel=cancel, instructions=instructions
        )


class StatefulAuth(FakeAuth):
    def __init__(self):
        self.is_authenticated = False
        self.events = []

    def login(self, visit, _read_line):
        del visit
        self.is_authenticated = True
        self.events.append("login")

    def logout(self):
        self.is_authenticated = False
        self.events.append("logout")


class ToolModel(FakeModel):
    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        del tools, cancel
        self._record_input(input_items, instructions)
        if len(self.inputs) > 1:
            return self._final()
        return self._call()

    def _call(self):
        yield from ()
        document = (
            "*** Begin Patch\n*** Add File: made.txt\n+hello\n*** End Patch\n"
        )
        return {
            "output": [
                {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "fs",
                    "arguments": json.dumps({
                        "ops": [
                            {"key": "a1", "op": "patch", "document": document}
                        ],
                        "expect": {"expected_lines": 1000},
                    }),
                }
            ],
            "usage": TEST_USAGE,
        }

    def _final(self):
        text = "done"
        yield {"type": "text", "text": text}
        yield {"type": "content_end"}
        return {
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                }
            ],
            "usage": TEST_USAGE,
        }


class AnsiRunModel(ToolModel):
    def _call(self):
        yield from ()
        return {
            "output": [
                {
                    "type": "function_call",
                    "call_id": "ansi_run_1",
                    "name": "run",
                    "arguments": json.dumps({
                        "command": [
                            sys.executable,
                            "-c",
                            "import os; os.write(1, b'\\x1b[31mred\\x1b[0m')",
                        ],
                        "expect": {"expected_bytes": 1000, "expected_time": 10},
                    }),
                }
            ],
            "usage": TEST_USAGE,
        }


class ToolRoundsModel(ToolModel):
    def __init__(self, *rounds):
        super().__init__()
        self._rounds = rounds

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        del tools, cancel
        self._record_input(input_items, instructions)
        if len(self.inputs) > len(self._rounds):
            return self._final()
        return self._call()

    def _call(self):
        yield from ()
        return {
            "output": self._rounds[len(self.inputs) - 1],
            "usage": TEST_USAGE,
        }


def tool_call(call_id, name, arguments):
    return {
        "type": "function_call",
        "call_id": call_id,
        "name": name,
        "arguments": (
            arguments if isinstance(arguments, str) else json.dumps(arguments)
        ),
    }


class FailedRunModel(ToolModel):
    def _call(self):
        yield from ()
        return {
            "output": [
                {
                    "type": "function_call",
                    "call_id": "failed_run_1",
                    "name": "run",
                    "arguments": json.dumps({
                        "command": [
                            sys.executable,
                            "-c",
                            "print('failed output'); raise SystemExit(7)",
                        ],
                        "expect": {"expected_bytes": 1000, "expected_time": 10},
                        "key": "failed-run",
                    }),
                }
            ],
            "usage": TEST_USAGE,
        }


class CommandOutputCapture(io.StringIO):
    def __init__(self):
        super().__init__()
        self.command_outputs = []

    def write_command_output(self, data):
        self.command_outputs.append(data)


class EmptyToolClient(TestToolClient):
    pass


class FileToolClient(EmptyToolClient):
    def entries(self):
        return [
            self.entry({
                "type": "function",
                "name": "fs",
                "parameters": {"type": "object", "properties": {}},
            })
        ]


class SessionInfoModel(ToolModel):
    def __init__(self):
        super().__init__()
        self.offered_tools = []

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        self.offered_tools.append(json.loads(json.dumps(tools)))
        return super().stream_response(
            input_items, tools=tools, cancel=cancel, instructions=instructions
        )

    def _call(self):
        yield from ()
        return {
            "output": [
                {
                    "type": "function_call",
                    "call_id": "session_info_1",
                    "name": "session_info",
                    "arguments": json.dumps({
                        "key": "inspect-session",
                        "expect": {"expected_bytes": 100000},
                    }),
                }
            ],
            "usage": TEST_USAGE,
        }


class BackgroundToolClient(EmptyToolClient):
    def __init__(self):
        self.started = threading.Event()
        self._poll = threading.Event()
        self.calls = []

    def entries(self):
        return [
            self.entry({
                "type": "function",
                "name": "slow",
                "description": "A controlled background tool.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "expect": {
                            "type": "object",
                            "properties": {"expected_time": {"type": "number"}},
                        }
                    },
                    "required": ["expect"],
                },
                "strict": False,
            })
        ]

    def invoke(self, name, fields, inputs, cancel, output_path):
        assert cancel is not None
        assert output_path is not None
        output_path.write_text("partial", encoding="utf-8")
        self.calls.append((name, inputs.cwd, fields))
        self.started.set()
        while not cancel.is_cancelled:
            self._poll.wait(0.01)
        return ToolResult("stopped")


class BackgroundModel(ToolModel):
    def __init__(self, started):
        super().__init__()
        self._started = started
        self.offered_tools = []

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        del cancel
        self._record_input(input_items, instructions)
        self.offered_tools.append(json.loads(json.dumps(tools)))
        if len(self.inputs) == 1:
            return self._background_call()
        if len(self.inputs) == 2:
            assert self._started.wait(1)
            return self._ps_call()
        if len(self.inputs) == 3:
            return self._kill_call()
        return self._final()

    def _background_call(self):
        yield from ()
        return {
            "output": [
                {
                    "type": "function_call",
                    "call_id": "background_1",
                    "name": "slow",
                    "arguments": json.dumps({
                        "expect": {"expected_time": 60},
                        "background": True,
                    }),
                }
            ],
            "usage": TEST_USAGE,
        }

    def _ps_call(self):
        yield from ()
        return {
            "output": [
                {
                    "type": "function_call",
                    "call_id": "ps_1",
                    "name": "ps",
                    "arguments": json.dumps({
                        "key": "list-jobs",
                        "expect": {"expected_bytes": 10000},
                    }),
                }
            ],
            "usage": TEST_USAGE,
        }

    def _kill_call(self):
        yield from ()
        return {
            "output": [
                {
                    "type": "function_call",
                    "call_id": "kill_1",
                    "name": "kill",
                    "arguments": json.dumps({
                        "key": "stop-jobs",
                        "job": "slow",
                        "expect": {"expected_bytes": 10000},
                    }),
                }
            ],
            "usage": TEST_USAGE,
        }


class TruncatedArgumentsModel(ToolModel):
    def _call(self):
        yield from ()
        return {
            "output": [
                {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "fs",
                    "arguments": '{"ops": [{"key": "a1", "op": "read", "pa',
                }
            ],
            "usage": TEST_USAGE,
        }


class RetentionModel(FakeModel):
    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        del tools, cancel
        self._record_input(input_items, instructions)
        if len(self.inputs) == 1:
            return self._call()
        if len(self.inputs) == 2:
            return self._retention()
        return self._final()

    def _call(self):
        yield from ()
        return {
            "output": [
                {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "fs",
                    "arguments": json.dumps({
                        "ops": [],
                        "expect": {"expected_bytes": 100000},
                    }),
                }
            ],
            "usage": TEST_USAGE,
        }

    def _retention(self):
        yield from ()
        return {
            "output": [
                {
                    "type": "function_call",
                    "call_id": "retain_1",
                    "name": "tool_result_retention",
                    "arguments": json.dumps({
                        "call_id": "call_1",
                        "disposition": "summarize",
                        "expect": {"expected_bytes": 10000},
                        "characterization": "empty batch result",
                        "reason": "it contains no useful data",
                        "summary": "The batch result was empty.",
                    }),
                },
                {
                    "type": "function_call",
                    "call_id": "call_2",
                    "name": "fs",
                    "arguments": json.dumps({
                        "ops": [],
                        "expect": {"expected_bytes": 100000},
                    }),
                },
            ],
            "usage": TEST_USAGE,
        }

    def _final(self):
        text = "done"
        yield {"type": "text", "text": text}
        yield {"type": "content_end"}
        return {
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                }
            ],
            "usage": TEST_USAGE,
        }


class FinalRetentionModel(ToolModel):
    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        del tools, cancel
        self._record_input(input_items, instructions)
        if len(self.inputs) == 1:
            return self._call()
        if len(self.inputs) == 2:
            return self._final_with_retention()
        return self._final()

    def _final_with_retention(self):
        text = "done"
        yield {"type": "text", "text": text}
        yield {"type": "content_end"}
        return {
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                },
                self._retention_call(),
            ],
            "usage": TEST_USAGE,
        }

    def _retention_call(self):
        return {
            "type": "function_call",
            "call_id": "retain_1",
            "name": "tool_result_retention",
            "arguments": json.dumps({
                "call_id": "call_1",
                "disposition": "summarize",
                "summary": "The tool returned a large result.",
                "expect": {"expected_bytes": 10000},
            }),
        }


class MissingFinalRetentionModel(FinalRetentionModel):
    def _final_with_retention(self):
        yield from ()
        return {"output": [self._retention_call()], "usage": TEST_USAGE}


class CommentaryRetentionModel(FinalRetentionModel):
    def _final_with_retention(self):
        text = "Working on main."
        yield {"type": "text", "text": text}
        yield {"type": "content_end"}
        return {
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [{"type": "output_text", "text": text}],
                },
                self._retention_call(),
            ],
            "usage": TEST_USAGE,
        }


class FinalPhaseRetentionModel(FinalRetentionModel):
    def _final_with_retention(self):
        text = "done"
        yield {"type": "text", "text": text}
        yield {"type": "content_end"}
        return {
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "phase": "final_answer",
                    "content": [{"type": "output_text", "text": text}],
                },
                self._retention_call(),
            ],
            "usage": TEST_USAGE,
        }


class LargeResultToolClient(EmptyToolClient):
    def entries(self):
        return [
            self.entry({"type": "function", "name": "fs", "parameters": {}})
        ]

    def invoke(self, name, fields, inputs, cancel, output_path):
        return ToolResult("x " * (RETENTION_DECISION_MIN_TOKENS + 1))


@pytest.fixture
def session_runner(
    session_owner, session_shutdown, monkeypatch, tmp_path, make_history
):
    def run(terminal_input, model, **options):
        output = options.get("output", io.StringIO())
        with closing(make_history(tmp_path / "conversation.jsonl")) as history:
            monkeypatch.setattr(sys, "stdin", io.StringIO(terminal_input))
            factory = options.get("ai_session_factory")
            ai_sessions = [
                AiSession(
                    "primary",
                    model,
                    history,
                    primary=True,
                    tool_client=options.get("tool_client"),
                    owner=session_owner,
                )
                if factory is None
                else factory(model, history)
            ]
            for ai in ai_sessions:
                if ai.directories is None:
                    ai.directories = DirectoryState(tmp_path)
            with (tmp_path / "prefix.log").open("w+b") as prefix:
                with redirect_stdout(output):
                    run_session(
                        io.StringIO(),
                        prefix,
                        io.StringIO(),
                        tmp_path,
                        quiet=options.get("quiet", True),
                        color=options.get("color", False),
                        startup_files=options.get("startup_files", ()),
                        max_shell_output_bytes=500000,
                        max_background_jobs=8,
                        git_root=tmp_path,
                        ai_sessions=ai_sessions,
                        airc=options.get("airc"),
                        doctor=options.get("doctor"),
                        timeouts=options.get("timeouts", SessionTimeouts()),
                        custom_commands=options.get("custom_commands"),
                        skills=options.get("skills"),
                        initial_prompt=options.get("initial_prompt"),
                        show_process=options.get("show_process", True),
                        model_providers=options.get("model_providers"),
                        max_tool_rounds=options.get("max_tool_rounds", 0),
                        paste_command=options.get("paste_command"),
                        paste_config=options.get("paste_config"),
                        copy_command=options.get("copy_command"),
                        take_pending_input=options.get("take_pending_input"),
                        input_waiting=options.get("input_waiting"),
                        shutdown=session_shutdown,
                        input_history=InputHistory(),
                    )
        prefix_bytes = (tmp_path / "prefix.log").read_bytes()
        return (output.getvalue(), json.dumps(history.items()), prefix_bytes)

    return run


def test_short_clipboard_text_reaches_model_without_file_read(
    session_runner, tmp_path
):
    result = record_output(
        tmp_path, b"one-shot paste", kind="text", filename="clip.txt"
    )
    filename = result["output_path"].rsplit("/", 1)[-1]
    model = FakeModel(["ok"])
    config = SimpleNamespace(inline_max_bytes=4096, inline_max_lines=10)

    _output, conversation, _prefix = session_runner(
        f"explain [pasted {filename}]\n/exit\n", model, paste_config=config
    )

    submitted = model.inputs[0][-1]["content"][0]["text"]
    assert "one-shot paste</pasted_text>" in submitted
    assert "one-shot paste</pasted_text>" in conversation


@pytest.fixture
def builtin_tool_client(tmp_path):
    server = make_builtin_server(
        tmp_path,
        UndoManager(tmp_path / "undo"),
        tmp_path,
        max_shell_output_bytes=500000,
    )
    return ToolClient(server)


def test_context_reads_keep_model_content_and_compact_replay(
    session_runner, tmp_path, builtin_tool_client
):
    payloads = {
        "first.py": "first_context_payload\n",
        "second.py": "second_context_payload\n",
    }
    for path, payload in payloads.items():
        (tmp_path / path).write_text(payload)
    model = ToolRoundsModel([
        tool_call(
            "read-context",
            "fs",
            {
                "ops": [
                    {"key": path, "op": "read", "path": path}
                    for path in payloads
                ],
                "expect": {"expected_bytes": 10000},
            },
        )
    ])

    live, conversation, prefix = session_runner(
        "inspect\n/exit\n", model, tool_client=builtin_tool_client
    )
    replay = io.StringIO()
    replay_transcript(
        tmp_path / "prefix.log",
        color=False,
        pygments_style="one-dark",
        stream=replay,
    )

    for path, payload in payloads.items():
        assert path in live
        assert path in replay.getvalue()
        assert payload.strip() not in live
        assert payload.strip() not in replay.getvalue()
        assert payload.strip() in conversation
        assert payload.encode().strip() in prefix


def test_mixed_context_and_edit_preserves_full_diff_on_replay(
    session_runner, tmp_path, builtin_tool_client
):
    (tmp_path / "source.py").write_text("private_context_payload\n")
    (tmp_path / "edited.txt").write_text("surrounding_context\nbefore\n")
    additions = [f"added_line_{index}" for index in range(25)]
    document = (
        "*** Begin Patch\n*** Update File: edited.txt\n@@\n"
        " surrounding_context\n-before\n"
        + "".join(f"+{line}\n" for line in additions)
        + "*** End Patch\n"
    )
    model = ToolRoundsModel([
        tool_call(
            "read-and-edit",
            "fs",
            {
                "ops": [
                    {"key": "read-source", "op": "read", "path": "source.py"},
                    {"key": "edit", "op": "patch", "document": document},
                ],
                "expect": {"expected_bytes": 20000},
            },
        )
    ])

    live, conversation, _prefix = session_runner(
        "change\n/exit\n", model, tool_client=builtin_tool_client
    )
    replay = io.StringIO()
    replay_transcript(
        tmp_path / "prefix.log",
        color=False,
        pygments_style="one-dark",
        stream=replay,
    )

    assert "private_context_payload" in conversation
    for rendered in (live, replay.getvalue()):
        assert "private_context_payload" not in rendered
        assert "surrounding_context" in rendered
        assert "-before" in rendered
        for line in additions:
            assert f"+{line}" in rendered


def test_tool_round_runs_and_feeds_result_back(
    session_runner, tmp_path, builtin_tool_client
):
    model = ToolModel()

    output, conversation, prefix = session_runner(
        "make it\n/exit\n", model, tool_client=builtin_tool_client, color=True
    )

    assert (tmp_path / "made.txt").read_text() == "hello\n"
    assert "function_call_output" in conversation
    rendered = re.sub(r"\x1b\[[0-9;]*m", "", output)
    assert "a1 — applied" in rendered
    assert "+++ made.txt" in rendered
    assert b"```diff" in prefix
    assert b"+++ made.txt" in prefix


def test_missing_usage_does_not_block_tool_round(
    session_runner, tmp_path, builtin_tool_client
):
    class ModelWithoutUsage(ToolModel):
        def stream_response(self, *args, **kwargs):
            response = yield from super().stream_response(*args, **kwargs)
            return {**response, "usage": None}

    model = ModelWithoutUsage()
    output, _, _ = session_runner(
        "make it\n/usage\n/exit\n", model, tool_client=builtin_tool_client
    )

    assert (tmp_path / "made.txt").read_text() == "hello\n"
    assert any(
        item.get("type") == "function_call_output" for item in model.inputs[1]
    )
    assert "turn failed" not in output
    assert "no usage recorded for this session" in output


@pytest.mark.parametrize("summary_fails", [False, True])
@pytest.mark.parametrize("cover_active_request", [False, True])
def test_automatic_compaction_installs_between_tool_rounds(
    session_owner, session_runner, summary_fails, cover_active_request
):
    pending = []
    sessions = []

    class Model(FakeModel):
        def __init__(self):
            super().__init__()
            self.summary_started = threading.Event()
            self.summary_release = threading.Event()
            self.summary_input = None

        def stream_response(
            self, input_items, tools=None, cancel=None, *, instructions=None
        ):
            del cancel
            if tools is None:
                self.summary_input = input_items
                return self._summary()
            self._record_input(input_items, instructions)
            return self._round(len(self.inputs))

        def _summary(self):
            self.summary_started.set()
            if not self.summary_release.wait(timeout=1):
                message = "summary was not released during the tool round"
                raise TimeoutError(message)
            if summary_fails:
                message = "round summary failed"
                raise RuntimeError(message)
            yield from ()
            return {
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Old work summarized.",
                            }
                        ],
                    }
                ]
            }

        def _round(self, index):
            if index < 4:
                output = [
                    tool_call(
                        f"round-{index}",
                        "fs",
                        {"round": index, "expect": {"expected_bytes": 10000}},
                    )
                ]
            else:
                output = [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "done"}],
                    }
                ]
            yield from ()
            return {
                "output": output,
                "usage": {
                    **TEST_USAGE,
                    "input_tokens": 1000 if index in (2, 3) else 100,
                },
            }

    class Tools(FileToolClient):
        def invoke(self, name, fields, inputs, cancel, output_path):
            index = fields["round"]
            if index == 3:
                assert model.summary_started.wait(timeout=1)
                model.summary_release.set()
                work = sessions[0].compaction._work
                assert work is not None and work.wait(timeout=1)
                pending.append("new instruction during the tool round")
            return ToolResult(f"round {index} result")

    def take_pending(message):
        lines = list(pending)
        pending.clear()
        return [message(line) for line in lines]

    with Shutdown() as shutdown:

        def make_ai(model, history):
            history.append(message_item("user", "old request"))
            history.append(message_item("assistant", "old work marker " * 1000))
            ai = AiSession(
                "primary",
                model,
                history,
                primary=True,
                tool_client=client,
                shutdown=shutdown,
                compaction_config={
                    "target_tokens": 128,
                    "trigger_tokens": 200,
                    "output_reserve_tokens": 0,
                    "input_reserve_tokens": 0,
                    "max_chunk_tokens": 120000 if cover_active_request else 1,
                },
                compaction_shutdown_timeout=1,
                owner=session_owner,
            )
            sessions.append(ai)
            return ai

        model = Model()
        client = Tools()
        try:
            output, conversation, prefix = session_runner(
                "continue\n/exit\n",
                model,
                tool_client=client,
                ai_session_factory=make_ai,
                take_pending_input=take_pending,
            )
        finally:
            model.summary_release.set()
            for ai in sessions:
                ai.close()

    assert model.summary_started.is_set()
    latest = model.inputs[-1]
    calls = {
        item["call_id"]
        for item in latest
        if item.get("type") == "function_call"
    }
    results = {
        item["call_id"]
        for item in latest
        if item.get("type") == "function_call_output"
    }
    expected = {"round-3"}
    if summary_fails or not cover_active_request:
        expected |= {"round-1", "round-2"}
    assert calls == results == expected
    if cover_active_request:
        assert model.summary_input is not None
        prompt = model.summary_input[0]["content"][0]["text"]
        body = unescape(prompt.removeprefix("<user>").removesuffix("</user>"))
        summarized = json.loads(body.removeprefix(f"{COMPACTION_PROMPT}\n\n"))
        summarized_calls = {
            item["call_id"]
            for item in summarized
            if item.get("type") == "function_call"
        }
        summarized_results = {
            item["call_id"]
            for item in summarized
            if item.get("type") == "function_call_output"
        }
        assert summarized_calls == summarized_results == {"round-1", "round-2"}
    assert "new instruction during the tool round" in json.dumps(latest)
    exchange, input_tokens = sessions[0].last_measurement()
    assert exchange.items == list(conversation_items(latest))
    assert input_tokens == 100
    assert b"round 3 result" in prefix
    if summary_fails:
        assert "round summary failed" in output
        assert "old work marker" in json.dumps(latest)
    else:
        assert any(COMPACTION_SUMMARY_PREFIX in str(item) for item in latest)
        assert "old work marker" not in json.dumps(latest)
        assert "old work marker" not in conversation


@pytest.mark.parametrize("arrival", ["generation", "tool"])
@pytest.mark.parametrize("fail_next_request", [False, True])
def test_interactive_message_reaches_next_tool_round(
    session_owner, tmp_path, make_history, arrival, fail_next_request
):
    messages = (
        "use existing code <please>",
        "in parsing.py",
        "actually syntax.py",
        "keep the interface",
        "also test it",
    )

    class Renderer:
        def __init__(self):
            self.commits = 0

        def wait_for(self, _worker):
            pass

        def commit_submission(self, submission):
            self.commits += 1

    class Model(ToolModel):
        def stream_response(
            self, input_items, tools=None, cancel=None, *, instructions=None
        ):
            if fail_next_request and len(self.inputs) == 1:
                self._record_input(input_items, instructions)
                worker.submit(TerminalSubmission("retry"))
                raise HttpError(503, "request failed after message collection")
            return super().stream_response(
                input_items,
                tools=tools,
                cancel=cancel,
                instructions=instructions,
            )

        def _call(self):
            if arrival == "generation":
                for text in messages:
                    worker.submit(TerminalSubmission(text))
            return (yield from super()._call())

        def _final(self):
            worker.submit(TerminalSubmission("/exit"))
            return (yield from super()._final())

    class Tools(FileToolClient):
        def invoke(self, name, fields, inputs, cancel, output_path):
            if arrival == "tool":
                for text in messages:
                    worker.submit(TerminalSubmission(text))
            assert cancel is not None
            assert not cancel.is_cancelled
            return ToolResult("tool completed")

    model = Model()
    renderer = Renderer()
    history = make_history(tmp_path / "conversation.jsonl")
    with (
        Shutdown() as shutdown,
        (tmp_path / "prefix.log").open("w+b") as prefix,
    ):

        def run_worker(read_line, cancel, shell_cancel):
            _run_session_loop(
                io.StringIO(),
                prefix,
                io.StringIO(),
                tmp_path,
                ais=SessionAis([
                    AiSession(
                        "primary",
                        model,
                        history,
                        primary=True,
                        tool_client=Tools(),
                        owner=session_owner,
                    )
                ]),
                input_history=None,
                quiet=True,
                color=False,
                pygments_style=None,
                max_shell_output_bytes=500000,
                max_background_jobs=8,
                read_line=read_line,
                record_history=False,
                cancel=cancel,
                shell_cancel=shell_cancel,
                timeouts=SessionTimeouts(thread_shutdown_seconds=1),
                shutdown=shutdown,
                take_pending_input=worker.take_pending,
                output=PlainSessionOutput(sys.stdout),
                custom_commands={},
            )

        worker = SessionWorker(
            renderer, run_worker, shutdown, shutdown_timeout_seconds=1
        )
        worker.submit(TerminalSubmission("start"))
        worker.start()
        assert worker.wait_finished(timeout=2)
        worker.raise_if_failed()
    history.close()
    assert len(model.inputs) == (3 if fail_next_request else 2)
    assert [
        item.get("type", item.get("role"))
        for item in conversation_items(model.inputs[1])
    ] == [
        "user",
        "function_call",
        "function_call_output",
        "user",
        "user",
        "user",
        "user",
        "user",
    ]
    assert [item["content"][0]["text"] for item in model.inputs[1][-5:]] == [
        "<user>use existing code &lt;please&gt;</user>",
        "<user>in parsing.py</user>",
        "<user>actually syntax.py</user>",
        "<user>keep the interface</user>",
        "<user>also test it</user>",
    ]
    assert renderer.commits == (8 if fail_next_request else 7)
    transcript = (tmp_path / "prefix.log").read_text()
    assert transcript.count("<user>also test it</user>") == 1
    assert transcript.index("tool completed") < transcript.index(
        "<user>also test it</user>"
    )
    restored = make_history(tmp_path / "conversation.jsonl")
    try:
        user_texts = [
            item["content"][0]["text"]
            for item in restored
            if item.get("role") == "user"
        ]
        assert user_texts.count("<user>also test it</user>") == 1
        if fail_next_request:
            assert model.inputs[2][-2]["content"][0]["text"] == (
                "<user>also test it</user>"
            )
    finally:
        restored.close()


def test_run_strips_ansi_only_from_model_copy(
    session_runner, tmp_path, builtin_tool_client
):
    model = AnsiRunModel()
    terminal = CommandOutputCapture()

    _, _, prefix = session_runner(
        "run it\n/exit\n",
        model,
        tool_client=builtin_tool_client,
        color=True,
        output=terminal,
    )

    result_text = next(
        item["output"]
        for item in model.inputs[1]
        if item.get("type") == "function_call_output"
        if item.get("call_id") == "ansi_run_1"
    )
    assert json.loads(result_text)["output"] == "red"
    assert terminal.command_outputs == [b"\x1b[31mred\x1b[0m"]
    assert b"<command-output" in prefix
    artifacts = tuple((tmp_path / "command_outputs").glob("*_output.log"))
    assert any(
        artifact.read_bytes() == b"\x1b[31mred\x1b[0m" for artifact in artifacts
    )


def test_failed_run_displays_and_returns_command_output(
    session_runner, builtin_tool_client
):
    model = FailedRunModel()
    terminal = CommandOutputCapture()

    output, _, _ = session_runner(
        "run it\n/exit\n",
        model,
        tool_client=builtin_tool_client,
        color=True,
        output=terminal,
    )

    assert terminal.command_outputs == [b"failed output\n"]
    assert "failed-run: error: exit code 7" in output
    result_text = next(
        item["output"]
        for item in model.inputs[1]
        if item.get("type") == "function_call_output"
        if item.get("call_id") == "failed_run_1"
    )
    assert json.loads(result_text)["output"] == "failed output\n"


def test_ai_can_call_session_info(session_runner):
    model = SessionInfoModel()

    session_runner("inspect it\n/exit\n", model, tool_client=EmptyToolClient())

    assert "session_info" in {tool["name"] for tool in model.offered_tools[0]}
    result = next(
        item["output"]
        for item in model.inputs[1]
        if item.get("type") == "function_call_output"
        and item.get("call_id") == "session_info_1"
    )
    report = json.loads(result)
    assert report["active_ais"][0]["name"] == "primary"
    assert report["session"]["directory"]


@pytest.mark.parametrize("background", [False, True])
def test_ai_clipboard_tools_share_artifacts_without_echo(
    session_runner, tmp_path, background
):
    class Clipboard:
        def __init__(self):
            self.data = b"private payload\x00\xff"
            self.reads = 0

        def read(self):
            self.reads += 1
            return self.data, "image/png"

        def copy(self, data, mime):
            assert mime == "text/plain"
            self.data = data
            return "test"

    clipboard = Clipboard()
    tools = (
        PasteTool(clipboard, tmp_path, max_bytes=1024),
        CopyTool(clipboard, tmp_path, max_bytes=1024),
    )
    client = ToolClient(
        make_builtin_server(
            tmp_path, UndoManager(tmp_path / "undo"), extra_tools=tools
        )
    )
    model = ToolRoundsModel([
        tool_call(
            "paste-test",
            "paste",
            {
                "key": "clipboard-input",
                "expect": {"expected_bytes": 1024},
                "background": background,
            },
        ),
        tool_call(
            "copy-test",
            "copy",
            {
                "key": "clipboard-output",
                "text": "replacement",
                "expect": {"expected_bytes": 1024},
                "background": background,
            },
        ),
    ])
    output, conversation, prefix = session_runner(
        "use clipboard\n/exit\n",
        model,
        tool_client=client,
        timeouts=SessionTimeouts(thread_shutdown_seconds=1),
        color=True,
    )
    results = {
        item["call_id"]: json.loads(item["output"])
        for item in json.loads(conversation)
        if item.get("type") == "function_call_output"
    }
    assert "private payload" not in conversation
    assert "private payload" not in output
    assert b"private payload" not in prefix
    if background:
        assert clipboard.reads == 0
        assert clipboard.data == b"private payload\x00\xff"
        assert set(results) == {"paste-test", "copy-test"}
        assert all("error" in value for value in results.values())
    else:
        path = results["paste-test"]["output_path"]
        assert (tmp_path / path).read_bytes() == b"private payload\x00\xff"
        assert "output" not in results["paste-test"]
        assert clipboard.data == b"replacement"
        assert "replacement" not in output


def test_session_info_command_does_not_call_model(session_runner, tmp_path):
    model = FakeModel()

    output, _, _ = session_runner("/session_info\n/exit\n", model)

    assert str(tmp_path) in output
    assert "Session:" in output
    assert '"id":' not in output
    assert '"session":' not in output
    assert model.inputs == []


@pytest.mark.parametrize("verbose", [False, True])
def test_skills_command_lists_effective_metadata_without_model_request(
    session_runner, tmp_path, verbose
):
    home = tmp_path / "home"
    for root, description in (
        (home / ".agents", "Superseded user guidance"),
        (tmp_path / ".agents", "Inspect selected artifacts"),
    ):
        path = root / "skills" / "inspect" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(
            "---\nname: inspect\n"
            f"description: {description}\n---\nPrivate skill body\n"
        )
    resources = discover_claude_resources(tmp_path, home)
    model = FakeModel()

    output, conversation, _ = session_runner(
        f"/skills{' -v' if verbose else ''}\n/exit\n",
        model,
        skills=resources.skills,
    )

    assert "inspect" in output
    assert "Inspect selected artifacts" in output
    if verbose:
        assert str(resources.skills["inspect"].path) in output
    else:
        assert str(resources.skills["inspect"].path) not in output
        assert "/skills -v" in output
    assert "project-agents" in output
    assert "programming-treatise" in output
    assert "Superseded user guidance" not in output
    assert "Private skill body" not in output
    assert model.inputs == []
    assert conversation == "[]"


@pytest.mark.parametrize("arguments", ["", " -v", " extra", " -v extra"])
def test_skills_command_empty_or_invalid_input_stays_local(
    session_runner, arguments
):
    model = FakeModel()

    output, conversation, _ = session_runner(
        f"/skills{arguments}\n/exit\n", model, skills={}
    )

    expected = (
        "No skills available."
        if arguments in {"", " -v"}
        else "usage: /skills [-v]"
    )
    assert expected in output
    assert model.inputs == []
    assert conversation == "[]"


@pytest.mark.parametrize("color", [False, True])
def test_skills_command_styles_entries_and_abbreviates_home_paths(
    session_runner, tmp_path, monkeypatch, color
):
    monkeypatch.setenv("HOME", str(tmp_path))
    skill = Skill(
        "inspect",
        "Inspect selected artifacts",
        "Private body",
        tmp_path / ".agents/skills/inspect/SKILL.md",
        source="user-agents",
    )
    output, conversation, _ = session_runner(
        "/skills -v\n/exit\n",
        FakeModel(),
        skills={"inspect": skill},
        color=color,
    )

    assert "~/.agents/skills/inspect/SKILL.md" in output
    assert str(tmp_path) not in output
    if color:
        assert "\x1b[1;38;2;86;182;194minspect\x1b[0m" in output
        assert "\x1b[38;2;85;85;85m" in output
    else:
        assert "inspect [user-agents]\n  Inspect selected artifacts\n" in output
        assert "\x1b[" not in output
    assert conversation == "[]"


def test_background_tool_runs_without_control_field_and_ps_lists_it(
    session_runner, tmp_path
):
    client = BackgroundToolClient()
    model = BackgroundModel(client.started)

    session_runner(
        "start it\n/exit\n",
        model,
        tool_client=client,
        timeouts=SessionTimeouts(thread_shutdown_seconds=1),
    )

    slow = next(
        tool for tool in model.offered_tools[0] if tool["name"] == "slow"
    )
    assert slow["parameters"]["properties"]["background"] == {
        "type": "boolean",
        "description": "Run this tool call in the background.",
    }
    assert {tool["name"] for tool in model.offered_tools[0]} >= {
        "ps",
        "kill",
        "ack",
    }
    assert client.calls == [("slow", str(tmp_path), {})]
    ps_output = next(
        item["output"]
        for item in model.inputs[2]
        if item.get("type") == "function_call_output"
        and item.get("call_id") == "ps_1"
    )
    job = json.loads(ps_output)["jobs"][0]
    assert job["name"] == "slow"
    assert job["output_bytes"] == len("partial")
    assert job["output_file"].startswith("command_outputs/")
    kill_output = next(
        item["output"]
        for item in model.inputs[3]
        if item.get("type") == "function_call_output"
        and item.get("call_id") == "kill_1"
    )
    assert json.loads(kill_output) == {"killed": [job["id"]], "unknown": []}


def test_ps_command_uses_the_model_ps_tool_and_renderer(session_runner):
    client = BackgroundToolClient()
    model = FakeModel()

    output, _, _ = session_runner(
        "/ps\n/exit\n",
        model,
        quiet=False,
        tool_client=client,
        timeouts=SessionTimeouts(thread_shutdown_seconds=1),
    )

    assert "No background jobs." in output
    assert "jobs:" not in output
    assert model.inputs == []


def test_kill_command_uses_the_model_kill_tool_and_renderer(session_runner):
    client = BackgroundToolClient()
    model = FakeModel()

    output, _, _ = session_runner(
        "/kill missing\n/exit\n",
        model,
        quiet=False,
        tool_client=client,
        timeouts=SessionTimeouts(thread_shutdown_seconds=1),
    )

    assert "missing" in output
    assert model.inputs == []


def test_tool_expectation_rejects_one_output_and_preserves_artifact(
    session_runner, tmp_path
):
    class Model(ToolModel):
        def _call(self):
            yield from ()
            return {
                "output": [
                    {
                        "type": "function_call",
                        "call_id": "call_loud",
                        "name": "loud",
                        "arguments": json.dumps({
                            "expect": {"expected_lines": 10}
                        }),
                    }
                ],
                "usage": TEST_USAGE,
            }

    class Tools(EmptyToolClient):
        def entries(self):
            return [
                self.entry({
                    "type": "function",
                    "name": "loud",
                    "description": "Return many lines.",
                    "parameters": {
                        "type": "object",
                        "properties": {"expect": {"type": "object"}},
                        "required": ["expect"],
                    },
                    "strict": True,
                })
            ]

        def invoke(self, name, fields, inputs, cancel, output_path):
            assert name == "loud"
            assert "expect" not in fields
            return ToolResult("x\n" * 100)

    model = Model()
    _, conversation, _ = session_runner(
        "make noise\n/exit\n", model, tool_client=Tools()
    )
    items = json.loads(conversation)
    outputs = [
        item for item in items if item.get("type") == "function_call_output"
    ]

    assert len(outputs) == 1
    rejected = json.loads(outputs[0]["output"])["rejected_tool_result"]
    assert rejected["exceeded"] == ["expected_lines"]
    assert rejected["actual"]["lines"] == 100
    artifact = tmp_path / rejected["output_file"]
    assert artifact.read_text() == "x\n" * 100
    assert len(model.inputs) == 2


def test_tool_catalog_is_frozen_for_each_user_turn(session_runner):
    class ClientSnapshot(EmptyToolClient):
        def __init__(self, names):
            self.names = names

        def entries(self):
            return [
                self.entry({
                    "name": name,
                    "description": "dynamic tool",
                    "parameters": {"type": "object", "properties": {}},
                })
                for name in self.names
            ]

        def invoke(self, name, fields, inputs, cancel, output_path):
            return ToolResult(name)

    class Client:
        def __init__(self):
            self.names = ["existing"]

        def snapshot(self):
            return ClientSnapshot(tuple(self.names))

    client = Client()

    class Model(FakeModel):
        def __init__(self):
            super().__init__(())
            self.offered = []

        def stream_response(
            self, input_items, tools=None, cancel=None, *, instructions=None
        ):
            del input_items, cancel, instructions
            assert tools is not None
            self.offered.append([tool["name"] for tool in tools])
            if len(self.offered) == 1:
                client.names.append("connected_during_turn")
                yield from ()
                return {
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": "call_existing",
                            "name": "existing",
                            "arguments": json.dumps({
                                "expect": {"expected_lines": 1}
                            }),
                        }
                    ],
                    "usage": TEST_USAGE,
                }
            text = "done"
            yield {"type": "text", "text": text}
            yield {"type": "content_end"}
            return {
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
                    }
                ],
                "usage": TEST_USAGE,
            }

    model = Model()
    combined = CombinedToolClient(client)
    session_runner("first\nsecond\n/exit\n", model, tool_client=combined)
    offered = [
        [name for name in names if name in client.names]
        for names in model.offered
    ]

    assert offered == [
        ["existing"],
        ["existing"],
        ["existing", "connected_during_turn"],
    ]


def test_runtime_report_is_sent_without_entering_history(
    session_runner, tmp_path
):
    model = FakeModel(("done",))
    startup_files = (
        {
            "path": str(tmp_path / "AGENTS.md"),
            "instructions": False,
            "digest": "123456789abc",
            "model_report_instructions": "Use the smallest change.\n",
        },
    )

    _, conversation, _ = session_runner(
        "inspect\n/exit\n", model, startup_files=startup_files
    )

    directory = model.inputs[0][0]["content"][0]["text"]
    assert "Current agent directory context" in directory
    report = conversation_items(model.inputs[0])[0]["content"][0]["text"]
    assert f"Working directory: {tmp_path}" in report
    assert "Use the smallest change." in report
    assert "Working directory:" not in conversation


def test_identity_block_prints_after_startup_file_notices(
    session_runner, tmp_path
):
    model = ConfigurableModel(("done",))
    startup_files = (
        {
            "path": str(tmp_path / "AGENTS.md"),
            "instructions": False,
            "digest": "123456789abc",
            "model_report_instructions": "Use the smallest change.\n",
        },
    )

    output, _, _ = session_runner(
        "/exit\n", model, startup_files=startup_files, quiet=False
    )

    assert output.index(f"Reading {tmp_path / 'AGENTS.md'}") < output.index(
        "CLIVE"
    )
    assert "Use the smallest change." not in output
    assert "Startup files read:" not in output
    assert "effort   medium" in output


def test_tool_failure_is_recorded_and_fed_back(session_runner):
    class FailingToolClient(FileToolClient):
        def invoke(self, name, fields, inputs, cancel, output_path):
            message = "broken tool"
            raise RuntimeError(message)

    model = ToolModel()
    output, conversation, _ = session_runner(
        "try it\n/exit\n", model, tool_client=FailingToolClient()
    )

    assert len(model.inputs) == 2
    result = model.inputs[1][-1]
    assert result["type"] == "function_call_output"
    assert "broken tool" in result["output"]
    assert "Recent tool calls to triage" not in json.dumps(model.inputs[1])
    assert "broken tool" in output
    assert "function_call_output" in conversation


def test_invalid_tool_arguments_are_discarded_and_reported(session_runner):
    class RecordingToolClient(EmptyToolClient):
        def __init__(self):
            self.calls = []

        def invoke(self, name, fields, inputs, cancel, output_path):
            self.calls.append(name)
            return ToolResult.from_details({})

    tool_client = RecordingToolClient()
    model = TruncatedArgumentsModel()
    _, conversation, _ = session_runner(
        "try it\n/exit\n", model, tool_client=tool_client
    )

    assert tool_client.calls == []
    assert len(model.inputs) == 2
    call = model.inputs[1][-2]
    assert call["type"] == "function_call"
    assert call["arguments"] == "{}"
    result = model.inputs[1][-1]
    assert result["type"] == "function_call_output"
    assert "were discarded" in result["output"]
    assert "function_call_output" in conversation


def test_model_triages_alongside_normal_tool_call(session_runner):
    class RetentionToolClient(EmptyToolClient):
        def entries(self):
            return [
                self.entry({"type": "function", "name": "fs", "parameters": {}})
            ]

        def invoke(self, name, fields, inputs, cancel, output_path):
            return ToolResult.from_details({
                "data": "x " * (RETENTION_DECISION_MIN_TOKENS + 1)
            })

    model = RetentionModel()

    _, conversation, _ = session_runner(
        "inspect\n/exit\n", model, tool_client=RetentionToolClient()
    )

    reminder = model.inputs[1][-1]["content"][0]["text"]
    assert "Recent tool calls to triage" in reminder
    assert "call_1 fs" in reminder
    assert len(model.inputs) == 3
    stripped = next(
        item
        for item in model.inputs[2]
        if item.get("type") == "function_call_output"
        and item.get("call_id") == "call_1"
    )
    retained = json.loads(stripped["output"])["retained_tool_result"]
    assert retained["raw_result"] == "removed"
    assert retained["summary"] == "The batch result was empty."
    assert "Recent tool calls to triage" not in conversation
    assert 'retention=\\"durable\\"' in conversation

    items = json.loads(conversation)
    retained_index = next(
        index
        for index, item in enumerate(items)
        if item.get("type") == "function_call_output"
        and item.get("call_id") == "retain_1"
    )
    assert (
        'retention="durable"' in items[retained_index + 1]["content"][0]["text"]
    )
    assert items[retained_index + 2]["call_id"] == "call_2"


@pytest.mark.parametrize(
    "session_tool",
    ["tool_result_retention", "ps", "kill", "ack", "session_info", "subagent"],
)
def test_mixed_tool_results_are_recorded_once_in_order(
    session_runner, session_tool
):
    limits = {"expect": {"expected_bytes": 100000}}
    model = ToolRoundsModel([
        tool_call("invalid", "fs", "{"),
        tool_call("rejected", session_tool, {"background": True, **limits}),
        tool_call("jobs", "ps", {"key": "jobs", **limits}),
        tool_call("ordinary", "fs", limits),
    ])
    _, conversation, _ = session_runner(
        "inspect\n/exit\n",
        model,
        tool_client=LargeResultToolClient(),
        timeouts=SessionTimeouts(thread_shutdown_seconds=1),
    )

    results = [
        item
        for item in json.loads(conversation)
        if item.get("type") == "function_call_output"
    ]
    assert [item["call_id"] for item in results] == [
        "invalid",
        "rejected",
        "jobs",
        "ordinary",
    ]
    assert "were discarded" in results[0]["output"]
    invalid = json.loads(results[0]["output"])["tool_error_details"]
    assert invalid["problems"][0]["path"] == "$"
    assert "Invalid JSON" in invalid["problems"][0]["message"]
    rejected = json.loads(results[1]["output"])
    assert rejected["error"] == "this tool cannot run in the background"
    if session_tool != "subagent":
        assert rejected["isError"] is True
        details = rejected["tool_error_details"]
        assert details["tool"] == session_tool
        assert details["input_schema"]["type"] == "object"
        assert any(
            problem["path"] == "$.background" for problem in details["problems"]
        )
    assert json.loads(results[2]["output"]) == {"jobs": []}
    assert results[3]["output"] == "x " * (RETENTION_DECISION_MIN_TOKENS + 1)


def test_job_controls_and_retention_remain_available_over_budget(
    session_runner,
):
    limits = {"expect": {"expected_bytes": 100000}}
    model = ToolRoundsModel(
        [tool_call("large", "fs", limits)],
        [
            tool_call("jobs", "ps", {"key": "jobs", **limits}),
            tool_call(
                "retain",
                "tool_result_retention",
                {"call_id": "large", "disposition": "keep", **limits},
            ),
            tool_call("ordinary", "fs", limits),
        ],
    )
    _, conversation, _ = session_runner(
        "inspect\n/exit\n",
        model,
        tool_client=LargeResultToolClient(),
        max_tool_rounds=1,
        timeouts=SessionTimeouts(thread_shutdown_seconds=1),
    )

    results = {
        item["call_id"]: item["output"]
        for item in json.loads(conversation)
        if item.get("type") == "function_call_output"
    }
    assert json.loads(results["jobs"]) == {"jobs": []}
    assert json.loads(results["retain"])["status"] == "keep"
    failure = json.loads(results["ordinary"])
    assert "Tool round limit reached" in failure["error"]
    assert failure["tool_error_details"]["tool"] == "fs"


def test_final_response_with_only_retention_calls_ends_turn(session_runner):
    model = FinalRetentionModel()

    _, conversation, _ = session_runner(
        "inspect\n/exit\n", model, tool_client=LargeResultToolClient()
    )

    assert len(model.inputs) == 2
    assert any(
        item.get("role") == "assistant" and item["content"][0]["text"] == "done"
        for item in json.loads(conversation)
    )
    assert "The tool returned a large result." in conversation


def test_one_shot_final_response_with_retention_is_displayed(session_runner):
    model = FinalRetentionModel()

    output, _, _ = session_runner(
        "ignored\n",
        model,
        tool_client=LargeResultToolClient(),
        initial_prompt="inspect",
        show_process=False,
    )

    assert "done" in output.splitlines()
    assert '"ops"' not in output
    assert "The tool returned a large result." not in output


def test_retention_calls_without_final_response_continue_turn(session_runner):
    model = MissingFinalRetentionModel()

    _, conversation, _ = session_runner(
        "inspect\n/exit\n", model, tool_client=LargeResultToolClient()
    )

    assert len(model.inputs) == 3
    assert any(
        item.get("role") == "assistant" and item["content"][0]["text"] == "done"
        for item in json.loads(conversation)
    )


@pytest.mark.parametrize(
    "targets",
    [(None, "call_1"), ("call_1", "call_2"), ("call_1", None, "call_2")],
)
def test_retention_progress_allows_final_answer(session_runner, targets):
    model = RetentionSequenceModel(targets)
    output, _, _ = session_runner(
        "", model, tool_client=LargeResultToolClient(), initial_prompt="inspect"
    )
    assert "done" in output
    assert len(model.inputs) == len(targets) + 2


@pytest.mark.parametrize(
    "targets",
    [
        ("call_1", "call_1", "call_1"),
        ("call_1", "retain_2", "retain_3"),
        (None, None),
    ],
)
def test_repeated_retention_without_progress_stops(session_runner, targets):
    model = RetentionSequenceModel(targets)
    output, _, _ = session_runner(
        "inspect\n/exit\n", model, tool_client=LargeResultToolClient()
    )
    assert "Repeated retention" in output
    assert len(model.inputs) == len(targets) + 1


class RetentionSequenceModel(FinalRetentionModel):
    def __init__(self, targets):
        super().__init__()
        self.targets = iter(targets)

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        self._record_input(input_items, instructions)
        if len(self.inputs) == 1:
            response = yield from self._call()
            first = response["output"][0]
            response["output"].append({**first, "call_id": "call_2"})
            return response
        try:
            target = next(self.targets)
        except StopIteration:
            return (yield from self._final())
        call = self._retention_call()
        call["call_id"] = f"retain_{len(self.inputs)}"
        args = json.loads(call["arguments"])
        if target is None:
            del args["expect"]
        else:
            args["call_id"] = target
            if target == "call_1":
                args["disposition"] = "keep"
                del args["summary"]
        call["arguments"] = json.dumps(args)
        return {"output": [call], "usage": TEST_USAGE}


def test_interactive_progress_failure_recovers_for_next_turn(session_runner):
    class RecoveringModel(ToolModel):
        def stream_response(
            self, input_items, tools=None, cancel=None, *, instructions=None
        ):
            self._record_input(input_items, instructions)
            if len(self.inputs) == 4:
                return (yield from self._final())
            assert len(self.inputs) < 4
            text = f"Progress {len(self.inputs)}"
            yield {"type": "text", "text": text}
            yield {"type": "content_end"}
            return {
                "usage": TEST_USAGE,
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "phase": "commentary",
                        "content": [{"type": "output_text", "text": text}],
                    }
                ],
            }

    model = RecoveringModel()
    output, conversation, _ = session_runner("first\nsecond\n/exit\n", model)
    assert "without a final response" in output
    assert len(model.inputs) == 4
    assert "<user>second</user>" not in json.dumps(model.inputs[1])
    assert "<user>second</user>" in json.dumps(model.inputs[2])
    for index in range(1, 4):
        assert output.count(f"Progress {index}") == 1
        assert conversation.count(f"Progress {index}") == 1
    assert "done" in output


def test_blank_text_with_only_retention_calls_continues_turn(session_runner):
    class BlankModel(FinalRetentionModel):
        def _final_with_retention(self):
            response = yield from super()._final_with_retention()
            response["output"][0]["content"][0]["text"] = " \n"
            return response

    model = BlankModel()
    session_runner(
        "inspect\n/exit\n", model, tool_client=LargeResultToolClient()
    )
    assert len(model.inputs) == 3


def test_commentary_with_only_retention_calls_continues_turn(session_runner):
    model = CommentaryRetentionModel()

    _, conversation, _ = session_runner(
        "inspect\n/exit\n", model, tool_client=LargeResultToolClient()
    )

    assert len(model.inputs) == 3
    assert any(
        item.get("role") == "assistant" and item["content"][0]["text"] == "done"
        for item in json.loads(conversation)
    )


def test_final_phase_with_only_retention_calls_ends_turn(session_runner):
    model = FinalPhaseRetentionModel()

    _, conversation, _ = session_runner(
        "inspect\n/exit\n", model, tool_client=LargeResultToolClient()
    )

    assert len(model.inputs) == 2
    assert any(
        item.get("role") == "assistant" and item["content"][0]["text"] == "done"
        for item in json.loads(conversation)
    )


def test_tool_result_can_require_retention_below_threshold(session_runner):
    class MarkedToolClient(EmptyToolClient):
        def entries(self):
            return [
                self.entry({"type": "function", "name": "fs", "parameters": {}})
            ]

        def invoke(self, name, fields, inputs, cancel, output_path):
            return ToolResult.from_details({RETENTION_REQUIRED_FIELD: True})

    model = RetentionModel()

    session_runner("inspect\n/exit\n", model, tool_client=MarkedToolClient())

    result = model.inputs[1][-2]["output"]
    assert estimate_tokens([result]) < RETENTION_DECISION_MIN_TOKENS
    reminder = model.inputs[1][-1]["content"][0]["text"]
    assert "Recent tool calls to triage" in reminder
    assert "call_1 fs" in reminder


def test_larger_results_remain_in_triage_reminders_longer():
    items = [
        {
            "type": "function_call",
            "call_id": "small",
            "name": "fs",
            "arguments": "{}",
        },
        {
            "type": "function_call_output",
            "call_id": "small",
            "output": "s " * (RETENTION_DECISION_MIN_TOKENS + 1),
        },
        {
            "type": "function_call",
            "call_id": "large",
            "name": "run",
            "arguments": "{}",
        },
        {
            "type": "function_call_output",
            "call_id": "large",
            "output": "l " * 10000,
        },
        {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "h " * 5000}],
        },
    ]

    reminder = _triage_reminder(items)
    text = reminder["content"][0]["text"]

    assert "large run" in text
    assert "small fs" not in text


def test_accepted_result_is_not_reminded_again():
    items = [
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "fs",
            "arguments": "{}",
        },
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": "x " * (RETENTION_DECISION_MIN_TOKENS + 1),
        },
        {
            "type": "function_call",
            "call_id": "retain_1",
            "name": "tool_result_retention",
            "arguments": json.dumps({
                "call_id": "call_1",
                "disposition": "keep",
                "expect": {"expected_bytes": 10000},
            }),
        },
        {
            "type": "function_call_output",
            "call_id": "retain_1",
            "output": json.dumps({"status": "keep"}),
        },
    ]

    assert _triage_reminder(items) is None


def test_failed_triage_result_is_reminded_again():
    items = [
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "fs",
            "arguments": "{}",
        },
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": "x " * (RETENTION_DECISION_MIN_TOKENS + 1),
        },
        {
            "type": "function_call",
            "call_id": "retain_1",
            "name": "tool_result_retention",
            "arguments": json.dumps({
                "call_id": "call_1",
                "disposition": "summarize",
                "expect": {"expected_bytes": 10000},
            }),
        },
        {
            "type": "function_call_output",
            "call_id": "retain_1",
            "output": "summary is required for summarize",
        },
    ]

    reminder = _triage_reminder(items)
    text = reminder["content"][0]["text"]

    assert "call_1 fs" in text


def test_triage_reminder_does_not_leapfrog_user_message_across_tool_rounds(
    session_runner,
):
    class StepModel(FakeModel):
        def stream_response(
            self, input_items, tools=None, cancel=None, *, instructions=None
        ):
            del tools, cancel
            self._record_input(input_items, instructions)
            round_index = len(self.inputs)
            if round_index == 1:
                return self._call("call_1")
            if round_index == 2:
                return self._text("turn 1 done")
            if round_index == 3:
                return self._call("call_2")
            return self._text("turn 2 done")

        def _call(self, call_id):
            yield from ()
            return {
                "output": [
                    {
                        "type": "function_call",
                        "call_id": call_id,
                        "name": "fs",
                        "arguments": json.dumps({
                            "ops": [],
                            "expect": {"expected_bytes": 100000},
                        }),
                    }
                ],
                "usage": TEST_USAGE,
            }

        def _text(self, text):
            yield {"type": "text", "text": text}
            yield {"type": "content_end"}
            return {
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
                    }
                ],
                "usage": TEST_USAGE,
            }

    model = StepModel()
    session_runner(
        "turn 1 prompt\nturn 2 prompt\n/exit\n",
        model,
        tool_client=LargeResultToolClient(),
    )
    assert len(model.inputs) == 4

    def item_text(item):
        content = item.get("content")
        if isinstance(content, list) and content:
            return content[0].get("text", "")
        return ""

    round_0_texts = [item_text(item) for item in model.inputs[2]]
    user_index_0 = next(
        idx for idx, text in enumerate(round_0_texts) if "turn 2 prompt" in text
    )
    reminder_index_0 = next(
        idx
        for idx, text in enumerate(round_0_texts)
        if "Recent tool calls to triage" in text
    )
    assert user_index_0 < reminder_index_0

    round_1_texts = [item_text(item) for item in model.inputs[3]]
    user_index_1 = next(
        idx for idx, text in enumerate(round_1_texts) if "turn 2 prompt" in text
    )
    reminder_index_1 = next(
        idx
        for idx, text in enumerate(round_1_texts)
        if "Recent tool calls to triage" in text
    )
    assert user_index_1 < reminder_index_1


def test_missing_tool_output_is_repaired_before_request(
    session_owner, session_shutdown, monkeypatch, tmp_path, history
):
    call = {
        "type": "function_call",
        "call_id": "call_1",
        "name": "fs",
        "arguments": '{"ops":[]}',
    }
    model = FakeModel(("recovered",))
    history.append(call)
    monkeypatch.setattr(sys, "stdin", io.StringIO("continue\n/exit\n"))
    with (tmp_path / "prefix.log").open("w+b") as prefix:
        run_session(
            io.StringIO(),
            prefix,
            io.StringIO(),
            tmp_path,
            ai_sessions=[
                AiSession(
                    "primary", model, history, primary=True, owner=session_owner
                )
            ],
            quiet=True,
            color=False,
            max_shell_output_bytes=500000,
            max_background_jobs=8,
            timeouts=SessionTimeouts(),
            shutdown=session_shutdown,
            input_history=InputHistory(),
        )

    request = conversation_items(model.inputs[0])
    assert request[0] == call
    repair = request[1]
    assert repair["type"] == "function_call_output"
    assert repair["call_id"] == "call_1"
    assert "did not complete" in repair["output"]


@pytest.mark.parametrize(
    ("partial", "error_type", "error_args", "report"),
    [
        pytest.param(
            "partial", HttpError, (500, "failed"), "request failed", id="http"
        ),
        pytest.param(
            None,
            RuntimeError,
            ("response failed: server is overloaded",),
            "turn failed: response failed: server is overloaded",
            id="unclassified",
        ),
    ],
)
def test_stream_failure_returns_to_prompt(
    session_runner, partial, error_type, error_args, report
):
    class Flaky(FakeModel):
        def stream_response(
            self, input_items, tools=None, cancel=None, *, instructions=None
        ):
            if self.inputs:
                return super().stream_response(
                    input_items,
                    tools=tools,
                    cancel=cancel,
                    instructions=instructions,
                )
            self._record_input(input_items, instructions)

            def fail():
                if partial is not None:
                    yield {"type": "text", "text": partial}
                raise error_type(*error_args)

            return fail()

    output, conversation, _ = session_runner(
        "first\nsecond\n/exit\n", Flaky(("ok",))
    )

    assert report in output
    assert "<user>second</user>" in conversation


def test_all_nonterminating_commands_work_together_with_fake_ai(
    session_runner, tmp_path, request
):
    class Result:
        kind = "llm"
        name = "fake/model"
        status = "ok"
        elapsed_ms = 3
        detail = "known response"

    class Doctor:
        def check_all(self):
            return (Result(),)

    class Clipboard:
        def __init__(self):
            self.data = b"clipboard-content"

        def read(self):
            return self.data, "text/plain"

        def copy(self, data, mime):
            assert mime == "text/plain"
            self.data = data
            return "test"

    clipboard = Clipboard()
    channel = AircChannel(
        tmp_path / "airc.jsonl", max_message_chars=8000, read_limit=50
    )
    request.addfinalizer(channel.close)
    commands = (
        "/help",
        "/paste",
        '/copy --text "copied text"',
        "/clear",
        "/compact",
        "/goal status",
        "/doctor",
        "/mcp",
        "/ps",
        "/kill missing",
        "/airc channel-ready",
        "/airc",
        "/interrupt @unknown leave unchanged",
        "/logout",
        "/status",
        "/login",
        "/model",
        "/models",
        "/skills",
        "/model changed-model",
        "/effort",
        "/effort high",
        "/status",
        "/usage",
        "/session_info",
        "/pwd",
        f"/pushd {tmp_path}",
        "/popd",
        "!printf shell-result",
        "question",
        "/exit",
    )
    invoked = {line.split()[0] for line in commands if line.startswith("/")}
    terminating = {"/new", "/restart"}
    assert invoked | terminating == {name for name, _help in COMMAND_HELP}
    model = ConfigurableModel(("ok",))
    auth = StatefulAuth()
    model.auth = auth
    terminal = CommandOutputCapture()

    output, conversation, _prefix = session_runner(
        "\n".join((*commands, "")),
        model,
        doctor=Doctor(),
        tool_client=EmptyToolClient(),
        airc=channel,
        timeouts=SessionTimeouts(thread_shutdown_seconds=1),
        output=terminal,
        paste_command=PasteTool(clipboard, tmp_path, max_bytes=1024),
        copy_command=CopyTool(clipboard, tmp_path, max_bytes=1024),
    )

    assert auth.events == ["logout", "login"]
    assert clipboard.data == b"copied text"
    assert [item["text"] for item in channel.read()["messages"]] == [
        "channel-ready",
        "/interrupt @unknown leave unchanged",
    ]
    assert "channel-ready" in output
    assert "channel-ready" not in conversation
    assert "clipboard-content" not in output
    assert auth.is_authenticated
    assert model.model == "changed-model"
    assert model.reasoning_effort == "high"
    assert model.settings_used == [("changed-model", "high")]
    assert len(model.inputs) == 1
    assert model.inputs[0][-1]["content"][0]["text"] == "<user>question</user>"
    assert "\x1b[2J\x1b[H" in output
    assert "compaction failed: compaction is disabled" in output
    assert "llm fake/model: ok (3 ms) known response" in output
    assert "No background jobs." in output
    assert "missing" in output
    assert "Signed out." in output
    assert "primary (primary) codex/test-model: not authenticated" in output
    assert "Signed in." in output
    assert "Model: codex/test-model" in output
    assert "Model: codex/changed-model" in output
    assert "Effort: medium" in output
    assert "Effort: high" in output
    assert "primary (primary) codex/changed-model: authenticated" in output
    assert 'status = "no usage recorded for this session"' in output
    assert "conversation.jsonl" in output
    assert terminal.command_outputs == [b"shell-result"]
    assert "ok" in output
    assert all(line in output for line in HELP_LINES)
    assert "/help" not in conversation
    assert "/model changed-model" not in conversation


@pytest.mark.parametrize("option", ["", " all=False", " all=True"])
def test_models_command_filters_without_a_model_request(session_runner, option):
    class Provider:
        def model_names(self):
            return ("gpt-4o", "future-agent")

    model = FakeModel()
    output, conversation, _ = session_runner(
        f"/models codex{option}\n/exit\n",
        model,
        model_providers={"codex": Provider()},
    )
    assert "codex/future-agent" in output
    assert ("codex/gpt-4o" in output) is (option == " all=True")
    assert model.inputs == []
    assert conversation == "[]"


@pytest.mark.parametrize(
    "arguments",
    [
        "all=maybe",
        "all=True all=False",
        "codex extra",
        "'unterminated",
        "missing",
        "--all",
    ],
)
def test_models_command_invalid_arguments_return_to_prompt(
    session_runner, arguments
):
    model = FakeModel()
    output, _, _ = session_runner(
        f"/models {arguments}\n/exit\n", model, model_providers={}
    )
    assert "/models:" in output
    assert model.inputs == []


def test_models_catalog_failure_does_not_end_session(session_runner):
    class Provider:
        def model_names(self):
            message = "catalog is offline"
            raise OSError(message)

    model = FakeModel(("still working",))
    output, _, _ = session_runner(
        "/models\nquestion\n/exit\n",
        model,
        model_providers={"codex": Provider()},
    )
    assert "/models: catalog is offline" in output
    assert "still working" in output
    assert len(model.inputs) == 1


def test_invalid_effort_does_not_change_setting(session_runner):
    model = ConfigurableModel()

    output, _, _ = session_runner("/effort enormous\n/exit\n", model)

    assert model.reasoning_effort == "medium"
    assert "usage: /effort" in output


def test_qualified_model_command_uses_active_provider(session_runner):
    model = ConfigurableModel()

    output, _, _ = session_runner("/model codex/changed\n/exit\n", model)

    assert model.model == "changed"
    assert "Model: codex/changed" in output


def test_model_command_rejects_provider_change(session_runner):
    model = ConfigurableModel()

    output, _, _ = session_runner("/model anthropic/other\n/exit\n", model)

    assert model.model == "test-model"
    assert "cannot switch provider" in output


def test_percent_command_expands_configured_prompt(session_runner):
    model = FakeModel(("done",))
    commands = {
        "review": PromptCommand(
            "review", "Review code", "Review $ARGUMENTS", None
        )
    }

    session_runner(
        "%review src/main.py\n/exit\n", model, custom_commands=commands
    )

    user_item = model.inputs[0][-1]
    assert user_item["content"][0]["text"] == (
        "<user>Review src/main.py</user>"
    )


def test_unknown_percent_command_does_not_reach_ai(session_runner):
    model = FakeModel()

    output, _, _ = session_runner("%missing\n/exit\n", model)

    assert "no such custom command: %missing" in output
    assert model.inputs == []


def test_authentication_failure_returns_to_prompt(session_runner):
    class SignedOut(FakeModel):
        def stream_response(
            self, input_items, tools=None, cancel=None, *, instructions=None
        ):
            del input_items, tools, cancel, instructions
            message = "sign in"
            raise NotAuthenticated(message)

    output, _, _ = session_runner("question\n/exit\n", SignedOut())

    assert "sign in" in output


@pytest.mark.parametrize(
    ("command", "repaint"), [("/restart", False), ("/restart --repaint", True)]
)
def test_restart_signal_has_no_output(
    session_owner,
    session_shutdown,
    monkeypatch,
    tmp_path,
    history,
    command,
    repaint,
):
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{command}\n"))
    output = io.StringIO()
    with (
        (tmp_path / "prefix.log").open("w+b") as prefix,
        redirect_stdout(output),
    ):
        with pytest.raises(RestartRequested) as caught:
            run_session(
                io.StringIO(),
                prefix,
                io.StringIO(),
                tmp_path,
                ai_sessions=[
                    AiSession(
                        "primary",
                        FakeModel(),
                        history,
                        primary=True,
                        owner=session_owner,
                    )
                ],
                quiet=True,
                color=False,
                max_shell_output_bytes=500000,
                max_background_jobs=8,
                timeouts=SessionTimeouts(),
                shutdown=session_shutdown,
                input_history=InputHistory(),
            )

    assert output.getvalue() == ""
    assert caught.value.repaint is repaint


@pytest.mark.parametrize(
    "command", ["/restart --unknown", "/restart 'unterminated"]
)
def test_invalid_restart_arguments_return_to_prompt(session_runner, command):
    output, conversation, _ = session_runner(f"{command}\n/exit\n", FakeModel())

    assert "/restart: error:" in output
    assert conversation == "[]"


def test_new_session_signal_has_no_output(
    session_owner, session_shutdown, monkeypatch, tmp_path, history
):
    monkeypatch.setattr(sys, "stdin", io.StringIO("/new\n"))
    output = io.StringIO()
    with (
        (tmp_path / "prefix.log").open("w+b") as prefix,
        redirect_stdout(output),
        pytest.raises(NewSessionRequested),
    ):
        run_session(
            io.StringIO(),
            prefix,
            io.StringIO(),
            tmp_path,
            ai_sessions=[
                AiSession(
                    "primary",
                    FakeModel(),
                    history,
                    primary=True,
                    owner=session_owner,
                )
            ],
            quiet=True,
            color=False,
            max_shell_output_bytes=500000,
            max_background_jobs=8,
            timeouts=SessionTimeouts(),
            shutdown=session_shutdown,
            input_history=InputHistory(),
        )

    assert output.getvalue() == ""


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("hello", (True, ())),
        ("/help", (True, HELP_LINES)),
        ("/clear", (True, ("\x1b[2J\x1b[H",))),
        ("/exit", (False, ())),
        ("help", (True, ())),
        ("clear", (True, ())),
        ("exit", (True, ())),
    ],
)
def test_builtin_commands(line, expected):
    assert execute_line(line) == expected


@pytest.mark.parametrize(
    ("line", "unknown"),
    [
        ("/restrat", True),
        ("/restart", False),
        ("/foo/bar.txt", False),
        ("/unknown explanation", False),
    ],
)
def test_unknown_slash_command(line, unknown):
    assert _unknown_slash_command(line) is unknown


def test_unknown_slash_command_does_not_call_model(session_runner):
    model = FakeModel()

    output, _, _ = session_runner("/restrat\n/exit\n", model)

    assert model.inputs == []
    assert "no such command: /restrat" in output


def test_conversation_prefix_is_byte_exact(session_runner):
    model = FakeModel(("first",))

    _, conversation, prefix = session_runner("caf\u00e9\n/exit\n", model)

    assert b"<user>caf\xc3\xa9</user>\n" in prefix
    first_item = json.loads(conversation)[0]
    assert first_item["content"][0]["text"] == "<user>caf\u00e9</user>"


def test_usage_is_written_only_to_meta_by_default(
    session_owner, session_shutdown, monkeypatch, tmp_path, history
):
    usage = {
        "input_tokens": 10,
        "output_tokens": 2,
        "input_tokens_details": {"cached_tokens": 5, "cache_write_tokens": 1},
    }
    model = FakeModel(("answer",), usage=usage)
    monkeypatch.setattr(sys, "stdin", io.StringIO("question\n/exit\n"))
    meta = io.StringIO()
    with (tmp_path / "prefix.log").open("w+b") as prefix:
        run_session(
            io.StringIO(),
            prefix,
            meta,
            tmp_path,
            ai_sessions=[
                AiSession(
                    "primary", model, history, primary=True, owner=session_owner
                )
            ],
            quiet=True,
            color=False,
            max_shell_output_bytes=500000,
            max_background_jobs=8,
            timeouts=SessionTimeouts(),
            shutdown=session_shutdown,
            input_history=InputHistory(),
        )
        assert b'meta="true"' not in prefix.read()
    meta_item = json.loads(meta.getvalue())
    assert 'meta="true"' in meta_item["content"][0]["text"]


def test_restored_conversation_is_sent_with_next_prompt(
    session_owner, session_shutdown, monkeypatch, tmp_path, make_history
):
    previous = {
        "role": "user",
        "content": [{"type": "input_text", "text": "<user>before</user>"}],
    }
    model = FakeModel(("continued",))
    output = io.StringIO()
    journal_path = tmp_path / "conversation.jsonl"
    earlier = make_history(journal_path)
    earlier.append(previous)
    earlier.close()
    prefix_path = tmp_path / "restored.log"
    monkeypatch.setattr(sys, "stdin", io.StringIO("after\n/exit\n"))
    with prefix_path.open("w+b") as prefix, redirect_stdout(output):
        run_session(
            io.StringIO(),
            prefix,
            io.StringIO(),
            prefix_path.parent,
            ai_sessions=[
                AiSession(
                    "primary",
                    model,
                    make_history(journal_path),
                    primary=True,
                    owner=session_owner,
                )
            ],
            quiet=True,
            color=False,
            max_shell_output_bytes=500000,
            max_background_jobs=8,
            timeouts=SessionTimeouts(),
            shutdown=session_shutdown,
            input_history=InputHistory(),
        )
    assert conversation_items(model.inputs[0])[0] == previous


def test_no_color_displays_decoded_model_text(session_runner):
    response = "hello & goodbye"
    output, _, _ = session_runner(
        "question\n/exit\n", FakeModel((response,)), color=False
    )
    assert "hello & goodbye" in output.splitlines()
    assert "<response>" not in output


def test_colorized_model_output_has_no_xml_label(session_runner):
    response = ("hello",)
    output, _, _ = session_runner(
        "question\n/exit\n", FakeModel(response), color=True
    )
    assert "\x1b[" in output
    assert "<response>" not in output


def test_empty_input_does_not_call_model(session_runner):
    model = FakeModel()
    session_runner("\n/exit\n", model)
    assert model.inputs == []


def test_initial_prompt_runs_one_turn_without_reading_stdin(
    session_owner, session_shutdown, monkeypatch, tmp_path, history
):
    model = FakeModel(("answer",))
    monkeypatch.setattr(sys, "stdin", io.StringIO("ignored\n"))
    output = io.StringIO()
    with (
        (tmp_path / "prefix.log").open("w+b") as prefix,
        redirect_stdout(output),
    ):
        run_session(
            io.StringIO(),
            prefix,
            io.StringIO(),
            tmp_path,
            ai_sessions=[
                AiSession(
                    "primary", model, history, primary=True, owner=session_owner
                )
            ],
            quiet=True,
            color=False,
            max_shell_output_bytes=500000,
            max_background_jobs=8,
            timeouts=SessionTimeouts(),
            initial_prompt="instructions",
            shutdown=session_shutdown,
            input_history=InputHistory(),
        )

    assert len(model.inputs) == 1
    assert conversation_items(model.inputs[0])[0]["content"][0]["text"] == (
        "<user>instructions</user>"
    )
    assert "answer" in output.getvalue().splitlines()


@pytest.mark.parametrize(
    ("show_process", "process_visible"), [(False, False), (True, True)]
)
def test_initial_prompt_process_visibility(
    session_runner, builtin_tool_client, show_process, process_visible
):
    model = ToolModel()

    output, _, prefix = session_runner(
        "ignored\n",
        model,
        tool_client=builtin_tool_client,
        initial_prompt="instructions",
        show_process=show_process,
    )

    assert "done" in output.splitlines()
    assert ("patch" in output) is process_visible
    assert ("made.txt" in output) is process_visible
    assert b'<call name="fs">' in prefix
    assert b"made.txt" in prefix


def test_named_prefix_routes_to_an_independent_ai(
    session_owner, session_shutdown, monkeypatch, tmp_path, make_history
):
    primary = FakeModel()
    reviewer = FakeModel(("reviewed",))
    primary_log = make_history(tmp_path / "conversation.jsonl")
    reviewer_log = make_history(tmp_path / "conversation.reviewer.jsonl")
    sessions = [
        AiSession(
            "primary", primary, primary_log, primary=True, owner=session_owner
        ),
        AiSession(
            "reviewer",
            reviewer,
            reviewer_log,
            primary=False,
            owner=session_owner,
        ),
    ]
    monkeypatch.setattr(
        sys, "stdin", io.StringIO("reviewer: check this\n/exit\n")
    )
    output = io.StringIO()
    with (
        (tmp_path / "prefix.log").open("w+b") as prefix,
        redirect_stdout(output),
    ):
        run_session(
            io.StringIO(),
            prefix,
            io.StringIO(),
            tmp_path,
            quiet=True,
            color=False,
            max_shell_output_bytes=500000,
            max_background_jobs=8,
            timeouts=SessionTimeouts(),
            ai_sessions=sessions,
            shutdown=session_shutdown,
            input_history=InputHistory(),
        )

    assert primary.inputs == []
    assert conversation_items(reviewer.inputs[0])[0]["content"][0]["text"] == (
        "<user>check this</user>"
    )
    assert primary_log.items() == ()
    assert "check this" in json.dumps(reviewer_log.items())
    assert "reviewer:" in output.getvalue().splitlines()


@pytest.mark.parametrize("quota_status", [None, "failed", "unavailable", "ok"])
def test_status_uses_header_fallback_through_client_facade(
    session_owner,
    session_shutdown,
    monkeypatch,
    tmp_path,
    history,
    quota_status,
):
    class StatusModel(FakeModel):
        supports_tools = True

    class QuotaChecker:
        def check(self, targets):
            if quota_status == "ok":
                return tuple(
                    QuotaResult(provider, "ok", plan="pro")
                    for provider, _auth, _config in targets
                )
            return tuple(
                QuotaResult(
                    provider, quota_status, detail="quota endpoint offline"
                )
                for provider, _auth, _config in targets
            )

    implementation = StatusModel(
        provider_limits={
            "x-ratelimit-limit-tokens": "1000",
            "x-ratelimit-remaining-tokens": "750",
        }
    )

    def fork(_model, _key):
        pytest.fail("/status should not fork a model client")

    client = LLMClient(
        implementation,
        lambda: ("test-model",),
        fork,
        context_window=lambda _provider, _model: 128_000,
        effort_options=lambda _model: (),
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO("/status\n/exit\n"))
    output = io.StringIO()
    with (
        (tmp_path / "prefix.log").open("w+b") as prefix,
        redirect_stdout(output),
    ):
        run_session(
            io.StringIO(),
            prefix,
            io.StringIO(),
            tmp_path,
            ai_sessions=[
                AiSession(
                    "primary",
                    client,
                    history,
                    primary=True,
                    owner=session_owner,
                )
            ],
            quiet=True,
            color=False,
            max_shell_output_bytes=500000,
            max_background_jobs=8,
            timeouts=SessionTimeouts(),
            quota_checker=None if quota_status is None else QuotaChecker(),
            quota_provider_configs={"codex": {}},
            shutdown=session_shutdown,
            input_history=InputHistory(),
        )

    shown = output.getvalue()
    if quota_status == "ok":
        assert "provider plan: pro" in shown
        assert "tokens quota:" not in shown
    else:
        assert "tokens quota: 750 / 1000 remaining" in shown
        if quota_status is not None:
            detail = f"provider quota: {quota_status}; quota endpoint offline"
            assert detail in shown


def test_status_shows_session_paths_without_model_request(
    session_runner, tmp_path
):
    model = FakeModel()

    output, conversation, _ = session_runner("/status\n/exit\n", model)

    assert f"Session path: {tmp_path}" in output
    assert f"Working directory: {tmp_path}" in output
    assert f"conversation: {tmp_path / 'conversation.jsonl'}" in output
    assert "/session_info" in output
    assert model.inputs == []
    assert conversation == "[]"


def test_status_lists_primary_and_secondary_ais(
    session_owner, session_shutdown, monkeypatch, tmp_path, make_history
):
    class QuotaChecker:
        def check(self, targets):
            assert len(tuple(targets)) == 2
            return (
                QuotaResult(
                    "codex",
                    "ok",
                    plan="pro",
                    windows=(
                        QuotaObservation("weekly", "7d", 604800, 8, None),
                    ),
                ),
                QuotaResult("codex", "failed", detail="HTTP 503"),
            )

    primary = FakeModel(
        provider_limits={
            "x-codex-primary-used-percent": "25",
            "x-codex-primary-window-minutes": "300",
            "x-ratelimit-limit-tokens": "1000",
            "x-ratelimit-remaining-tokens": "750",
            "x-ratelimit-reset-tokens": "2s",
        }
    )
    reviewer = FakeModel()
    sessions = [
        AiSession(
            "lead",
            primary,
            make_history(tmp_path / "conversation.jsonl"),
            primary=True,
            owner=session_owner,
        ),
        AiSession(
            "reviewer",
            reviewer,
            make_history(tmp_path / "conversation.reviewer.jsonl"),
            primary=False,
            owner=session_owner,
        ),
    ]
    monkeypatch.setattr(sys, "stdin", io.StringIO("/status\n/exit\n"))
    output = io.StringIO()
    with (
        (tmp_path / "prefix.log").open("w+b") as prefix,
        redirect_stdout(output),
    ):
        run_session(
            io.StringIO(),
            prefix,
            io.StringIO(),
            tmp_path,
            quiet=True,
            color=False,
            max_shell_output_bytes=500000,
            max_background_jobs=8,
            timeouts=SessionTimeouts(),
            ai_sessions=sessions,
            quota_checker=QuotaChecker(),
            quota_provider_configs={"codex": {}},
            shutdown=session_shutdown,
            input_history=InputHistory(),
        )

    assert "lead (primary) codex/test-model: authenticated" in output.getvalue()
    assert "reviewer codex/test-model: authenticated" in output.getvalue()
    for filename in ("conversation.jsonl", "conversation.reviewer.jsonl"):
        assert f"conversation: {tmp_path / filename}" in output.getvalue()
    assert "session tokens: 0 total" in output.getvalue()
    assert "provider plan: pro" in output.getvalue()
    assert "7d quota: 92% remaining; 8% used" in output.getvalue()
    assert "provider quota: failed; HTTP 503" in output.getvalue()


class ReasoningModel(FakeModel):
    """Emits the item kinds a reasoning model actually returns.

    The second reasoning item carries only an encrypted payload, which
    streams nothing and so is the case a transcript most easily loses.
    """

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        del tools, cancel
        self._record_input(input_items, instructions)

        def stream():
            yield {"type": "reasoning", "text": "weighing options"}
            yield {"type": "content_end"}
            yield {"type": "text", "text": "done"}
            yield {"type": "content_end"}
            return {
                "output": [
                    {
                        "type": "reasoning",
                        "summary": [
                            {"type": "summary_text", "text": "weighing options"}
                        ],
                        "encrypted_content": "opaque",
                    },
                    {
                        "type": "reasoning",
                        "summary": [],
                        "encrypted_content": "opaque",
                    },
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "done"}],
                    },
                ],
                "usage": TEST_USAGE,
            }

        return stream()


class FragmentTags:
    """Collects the tag of every top-level element in a fragment stream."""

    def __init__(self):
        self.tags = []
        self._depth = 0

    def start(self, name, _attributes):
        if self._depth == 1:
            self.tags.append(name)
        self._depth += 1

    def end(self, _name):
        self._depth -= 1


def prefix_fragments(prefix_bytes):
    """The tag of every top-level fragment in a prefix log."""
    collector = FragmentTags()
    parser = expat.ParserCreate()
    parser.StartElementHandler = collector.start
    parser.EndElementHandler = collector.end
    is_final = True
    parser.Parse(f"<stream>{prefix_bytes.decode()}</stream>", is_final)
    return collector.tags


def test_every_conversation_item_is_recorded_in_the_prefix_log(session_runner):
    _, conversation, prefix = session_runner(
        "question\n/exit\n", ReasoningModel()
    )

    items = json.loads(conversation)
    fragments = prefix_fragments(prefix)
    assert [item.get("type") or item["role"] for item in items] == [
        "user",
        "reasoning",
        "reasoning",
        "message",
    ]
    assert sorted(fragments) == sorted([
        "user",
        "reasoning",
        "reasoning",
        "response",
    ])
    assert "<reasoning>weighing options</reasoning>" in prefix.decode()
    assert "<reasoning></reasoning>" in prefix.decode()


def test_tool_call_arguments_are_recorded_in_the_prefix_log(
    session_runner, builtin_tool_client
):
    model = ToolModel()

    _, _, prefix = session_runner(
        "make it\n/exit\n", model, tool_client=builtin_tool_client
    )

    text = prefix.decode()
    assert '<call name="fs">' in text
    assert "*** Add File: made.txt" in text
    assert "call" in prefix_fragments(prefix)


def test_tool_call_without_client_stops_after_first_response(session_runner):
    model = ToolModel()
    output, _, prefix = session_runner(
        "question\n/exit\n", model, tool_client=None
    )
    assert "patch" in output
    assert "made.txt" in output
    assert b'<call name="fs">' in prefix
    assert len(model.inputs) == 1


def test_keyboard_interrupt_during_turn_reports_interrupted(session_runner):
    class InterruptingModel(FakeModel):
        def stream_response(
            self, input_items, tools=None, cancel=None, *, instructions=None
        ):
            del tools, cancel
            self._record_input(input_items, instructions)
            raise KeyboardInterrupt

    output, _, _ = session_runner(
        "hello\n/exit\n", InterruptingModel(), tool_client=None
    )
    assert "interrupted\n" in output


def test_keyboard_interrupt_during_stream_response():
    class StreamGenerator:
        def __init__(self):
            self.closed = False

        def __iter__(self):
            return self

        def __next__(self):
            raise KeyboardInterrupt

        def close(self):
            self.closed = True

    stream = StreamGenerator()
    with pytest.raises(KeyboardInterrupt):
        consume_response(
            stream,
            ResponsePresentation(
                io.BytesIO(), color=False, pygments_style="solarized-light"
            ),
            Cancellation(),
        )
    assert stream.closed
