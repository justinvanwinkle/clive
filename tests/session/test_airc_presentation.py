import io
import json

import pytest

from clive.providers.http import Cancellation
from clive.session.airc import AircChannel
from clive.session.airc import AircTool
from clive.session.loop import _append_airc_mentions
from clive.session.loop import _handle_airc_command
from clive.session.rendering import display_xml
from clive.session.rendering import output_item_fragment
from clive.session.rendering import replay_transcript
from clive.terminal.output import PlainSessionOutput
from clive.terminal.plain import render_terminal_output
from clive.tools.result import ToolResult
from tests.tool_server import execute_tool


@pytest.fixture
def channel(tmp_path):
    channel = AircChannel(
        tmp_path / "airc.jsonl", max_message_chars=1000, read_limit=2
    )
    yield channel
    channel.close()


def visible(presentation):
    stream = io.StringIO()
    display_xml(
        presentation,
        color=True,
        pygments_style=None,
        output=PlainSessionOutput(stream),
    )
    return render_terminal_output(stream.getvalue())


def test_airc_post_displays_chat_line_and_preserves_machine_result(channel):
    tool = AircTool(channel.register("alice", kind="agent"))
    result = {
        "id": 7,
        "sender": "alice",
        "sender_kind": "agent",
        "created_at": "2026-09-20T12:34:56+00:00",
        "text": "@bob hello <there> & welcome\nsecond line",
        "posted": True,
        "delivery_errors": [],
        "unresolved_mentions": ["bob"],
    }
    output = ToolResult.from_details(result)
    shown = visible(tool.present({}, output).render())
    assert "[12:34:56Z] <alice> @bob hello <there> & welcome" in shown
    assert "second line" in shown
    assert "* Unknown participant: @bob" in shown
    assert '"created_at"' not in shown
    assert tool.model_output({}, output) == json.dumps(result)


def test_airc_read_displays_public_chat_roster_and_pagination(channel):
    alice = channel.register("alice", kind="agent")
    channel.register("bob", kind="child")
    for text in ("first", "second", "third"):
        alice.post(text)
    tool = AircTool(alice)
    result = tool.execute(Cancellation())
    shown = visible(tool.present({}, result).render())
    assert "<alice> first" in shown
    assert "<alice> second" in shown
    assert "<alice> third" not in shown
    assert "alice (you)" in shown
    assert "bob" in shown
    assert "/airc /read 2" in shown
    assert '"messages"' not in shown


def test_airc_error_is_readable_without_json(channel):
    tool = AircTool(channel.register("alice", kind="agent"))
    result = execute_tool(tool, {"action": "post"})
    shown = visible(tool.present({}, result).render())
    assert "* AIRC error:" in shown
    assert "non-empty" in shown
    assert '"error"' not in shown


def test_airc_user_command_uses_chat_format(channel):
    stream = io.StringIO()
    _handle_airc_command(
        "/airc hello everyone",
        channel,
        PlainSessionOutput(stream),
        color=True,
        pygments_style=None,
    )
    shown = render_terminal_output(stream.getvalue())
    assert "<user> hello everyone" in shown
    assert '"posted"' not in shown


def test_airc_invocation_does_not_repeat_chat_text_as_arguments():
    fragment = output_item_fragment({
        "type": "function_call",
        "name": "airc",
        "call_id": "post",
        "arguments": json.dumps({"action": "post", "text": "hello"}),
    })
    assert visible(fragment).strip() == ""


def test_airc_control_characters_cannot_break_chat_rendering(channel):
    alice = channel.register("alice", kind="agent")
    message = alice.post("hello\x00\x1b[31m world")
    tool = AircTool(alice)
    shown = visible(tool.present({}, ToolResult.from_details(message)).render())
    assert "<alice> hello" in shown
    assert "world" in shown
    assert "<clive>" not in shown
    assert channel.read()["messages"][0]["text"] == "hello\x00\x1b[31m world"


def test_airc_mention_replay_shows_chat_and_retains_structured_input(
    channel, history, tmp_path
):
    alice = channel.register("alice", kind="agent")
    bob = channel.register("bob", kind="child")
    alice.post("@bob progress update")
    transcript = io.BytesIO()
    _append_airc_mentions(bob, history, transcript)
    path = tmp_path / "prefix.log"
    path.write_bytes(transcript.getvalue())
    output = io.StringIO()
    replay_transcript(path, color=True, pygments_style=None, stream=output)
    shown = render_terminal_output(output.getvalue())
    assert "<alice> @bob progress update" in shown
    assert '"sender"' not in shown
    assert '"sender": "alice"' in history.items()[0]["content"][0]["text"]
    assert bob.pending() == []
