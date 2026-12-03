import io
import json

import pytest

from clive.directories import DirectoryState
from clive.providers.http import Cancellation
from clive.session.airc import AircChannel
from clive.session.loop import _handle_airc_command
from clive.session.loop import _run_agent
from clive.session.loop import _run_session_loop
from clive.session.loop import AiSession
from clive.session.loop import SessionAis
from clive.session.loop import SessionTimeouts
from clive.session.subagents import AgentCancellation
from clive.session.subagents import SubagentTools
from clive.session.subagents import ToolRoundBudget
from clive.session.usage import UsageLedger
from clive.terminal.output import PlainSessionOutput
from clive.worker_thread import Shutdown
from tests.session.test_subagents import AgentModel
from tests.session.test_subagents import Tools


@pytest.fixture
def channel(tmp_path):
    channel = AircChannel(
        tmp_path / "airc.jsonl", max_message_chars=8000, read_limit=50
    )
    try:
        yield channel
    finally:
        channel.close()


class ChannelTools(Tools):
    def __init__(self, channel):
        super().__init__()
        self._channel = channel

    def invoke(self, name, fields, inputs, cancel, output_path):
        self._channel.post("user", "public-only-update")
        self._channel.post("user", "@child boundary-update")
        return super().invoke(name, fields, inputs, cancel, output_path)


def test_child_receives_mentions_at_each_request_boundary_only(
    tmp_path, channel
):
    child = channel.register("child", kind="child")
    channel.post("user", "not-mentioned")
    channel.post("user", "@child initial-update")
    model = AgentModel()
    directory = tmp_path / "child"
    directory.mkdir()
    with Shutdown() as shutdown:
        result = _run_agent(
            model,
            SubagentTools(ChannelTools(channel), "read_only"),
            [],
            "inspect",
            directory,
            AgentCancellation(),
            UsageLedger(tmp_path / "meta.jsonl", io.StringIO()),
            3,
            "read_only",
            shutdown=shutdown,
            airc=child,
            directory_state=DirectoryState(directory),
            round_budget=ToolRoundBudget(3),
        )

    assert "Read the file" in result
    first, second = (json.dumps(items) for items in model.inputs)
    assert "initial-update" in first
    assert "boundary-update" not in first
    assert second.count("initial-update") == 1
    assert second.count("boundary-update") == 1
    assert "public-only-update" not in second
    assert "not-mentioned" not in second
    assert child.pending() == []
    assert len(child.read()["messages"]) == 4
    assert all(
        "airc" in {item["name"] for item in catalog}
        for catalog in model.catalogs
    )
    injected = [
        item
        for item in model.inputs[-1]
        if "boundary-update" in json.dumps(item)
    ]
    assert injected[0]["role"] == "user"


class ChannelModel(AgentModel):
    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        del cancel
        self._record_input(input_items, instructions)
        self.catalogs.append(tools)
        if len(self.inputs) == 1:
            output = [
                {
                    "type": "function_call",
                    "call_id": "channel-post",
                    "name": "airc",
                    "arguments": json.dumps({
                        "key": "post-progress",
                        "expect": {"expected_bytes": 10000},
                        "action": "post",
                        "text": "@child parent-update",
                    }),
                }
            ]
        elif len(self.inputs) == 2:
            output = [
                {
                    "type": "function_call",
                    "call_id": "channel-read",
                    "name": "airc",
                    "arguments": json.dumps({
                        "key": "read-progress",
                        "expect": {"expected_bytes": 10000},
                        "action": "read",
                    }),
                }
            ]
        else:
            text = "channel checked"
            yield {"type": "text", "text": text}
            yield {"type": "content_end"}
            output = [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                }
            ]
        return {
            "output": output,
            "usage": {
                "input_tokens": 1,
                "output_tokens": 1,
                "input_tokens_details": {"cached_tokens": 0},
            },
        }


@pytest.mark.parametrize("ordinary_tools", [True, False])
def test_agent_tool_posts_to_shared_channel_and_reads_unmentioned_messages(
    session_owner, tmp_path, history, channel, ordinary_tools
):
    child = channel.register("child", kind="child")
    child.post("child-update-without-mention")
    model = ChannelModel()
    prompts = iter(("check channel", "/exit"))

    def read_line(_prompt):
        line = next(prompts)
        if line == "check channel":
            child.post("@primary please-check")
        return line

    ai = AiSession(
        "primary",
        model,
        history,
        primary=True,
        tool_client=Tools() if ordinary_tools else None,
        owner=session_owner,
    )
    with Shutdown() as shutdown:
        try:
            _run_session_loop(
                io.StringIO(),
                io.BytesIO(),
                io.StringIO(),
                tmp_path,
                ais=SessionAis([ai]),
                input_history=None,
                quiet=True,
                color=False,
                pygments_style=None,
                max_shell_output_bytes=10000,
                max_background_jobs=4,
                timeouts=SessionTimeouts(),
                read_line=read_line,
                record_history=False,
                shutdown=shutdown,
                show_process=False,
                airc=channel,
                output=PlainSessionOutput(io.StringIO()),
                shell_cancel=Cancellation(),
                cancel=Cancellation(),
                custom_commands={},
            )
            records = channel.read()["messages"]
            assert records[-1]["sender"] == "primary"
            assert records[-1]["text"] == "@child parent-update"
            assert child.pending()[-1]["id"] == records[-1]["id"]
            assert "child-update-without-mention" not in json.dumps(
                model.inputs[0]
            )
            assert "please-check" in json.dumps(model.inputs[0])
            if not ordinary_tools:
                assert {tool["name"] for tool in model.catalogs[0]} == {"airc"}
            assert "child-update-without-mention" in json.dumps(
                model.inputs[-1]
            )
        finally:
            ai.close()
    # Closing the AI removes the live registration, not public history.
    replacement = channel.register("primary", kind="agent")
    assert len(replacement.read()["messages"]) == 3


@pytest.mark.parametrize(
    ("line", "text"),
    [
        ("/airc general progress", "general progress"),
        (
            "/interrupt @child explain the delay",
            "/interrupt @child explain the delay",
        ),
        ("/airc /interrupt @child stop", "/interrupt @child stop"),
    ],
)
def test_user_channel_commands_preserve_text_and_deliver_mentions(
    channel, line, text
):
    child = channel.register("child", kind="child")
    output = PlainSessionOutput(io.StringIO())
    _handle_airc_command(
        line, channel, output, color=False, pygments_style=None
    )
    message = channel.read()["messages"][0]
    assert message["sender"] == "user"
    assert message["text"] == text
    assert child.pending() == ([message] if "@child" in text else [])


def test_user_channel_read_pages_and_errors_leave_channel_usable(channel):
    channel.post("user", "first")
    channel.post("user", "second")
    stream = io.StringIO()
    output = PlainSessionOutput(stream)
    _handle_airc_command(
        "/airc /read 1", channel, output, color=False, pygments_style=None
    )
    assert "second" in stream.getvalue()
    assert "first" not in stream.getvalue()
    _handle_airc_command(
        "/airc /read -1", channel, output, color=False, pygments_style=None
    )
    assert "AIRC:" in stream.getvalue()
    _handle_airc_command(
        "/airc still usable", channel, output, color=False, pygments_style=None
    )
    assert channel.read()["messages"][-1]["text"] == "still usable"
