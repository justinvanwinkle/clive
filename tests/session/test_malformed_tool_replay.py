import io
import json
import re

import pytest

from clive.editing.undo import UndoManager
from clive.session.rendering import call_message
from clive.session.rendering import replay_transcript
from clive.session.rendering import tool_call_display_message
from clive.session.rendering import XmlTerminalFilter
from clive.tools.server import ToolClient
from tests.session.test_loop import tool_call
from tests.session.test_loop import ToolRoundsModel
from tests.tool_server import make_builtin_server

pytest_plugins = ("tests.session.test_loop",)

_STYLE = re.compile(r"\x1b\[[0-9;]*m")


def test_unknown_result_does_not_hide_real_error_with_rejection_marker():
    output = json.dumps({
        "error": "remote authorization denied",
        "rejected_tool_result": {"exceeded": ["invented limit"]},
    })

    visible = tool_call_display_message("unknown", output)

    assert "remote authorization denied" in visible
    assert "invented limit" not in visible


@pytest.mark.parametrize("status", [{}, [], 7, None])
def test_unknown_result_with_invalid_status_remains_renderable(status):
    output = json.dumps({"status": status, "value": "private-body"})

    visible = tool_call_display_message("unknown", output)

    assert "private-body" not in visible
    assert "session history" in visible


def test_tail_recovers_after_malformed_nonclive_fragment():
    output = io.StringIO()
    with XmlTerminalFilter(
        color=False,
        pygments_style=None,
        stream=output,
        summarize_untrusted_legacy=True,
    ) as renderer:
        renderer.feed("<response>broken\x00</response>")
        renderer.feed('<clive>{"private":"secret-value"}</clive>')
        renderer.feed("<response>still usable</response>")

    shown = output.getvalue()
    assert "secret-value" not in shown
    assert "session history" in shown
    assert "still usable" in shown


def test_tail_preserves_malformed_response_without_showing_later_tool_data():
    output = io.StringIO()
    with XmlTerminalFilter(
        color=False,
        pygments_style=None,
        stream=output,
        summarize_untrusted_legacy=True,
    ) as renderer:
        renderer.feed(
            '<response>value < 0</response><clive>{"secret":"private-body"}'
            "</clive><response>later</response>"
        )

    shown = output.getvalue()
    assert "<response>value < 0</response>" in shown
    assert "private-body" not in shown
    assert "later" in shown


@pytest.mark.parametrize(
    "chunks",
    [
        ('<clive bad="\x00">secret-value</clive>',),
        ("<cli", 've bad="', '\x00">secret-value</clive>'),
        ("<clive", ' bad="\x00">secret-value</clive>'),
        tuple('<clive bad="\x00">secret-value</clive>'),
    ],
)
def test_tail_recovers_after_malformed_clive_opening_tag(chunks):
    output = io.StringIO()
    with XmlTerminalFilter(
        color=False,
        pygments_style=None,
        stream=output,
        summarize_untrusted_legacy=True,
    ) as renderer:
        for chunk in chunks:
            renderer.feed(chunk)
        renderer.feed("<response>still usable</response>")

    shown = output.getvalue()
    assert "secret-value" not in shown
    assert "still usable" in shown


@pytest.mark.parametrize("opening", ["<clive>", '<clive display="false">'])
def test_replay_recovers_response_after_unclosed_legacy_fragment(
    tmp_path, opening
):
    journal = tmp_path / "prefix.log"
    journal.write_text(
        opening
        + "private-body\n<response>visible answer</response>\n"
        + "<clive>later status</clive>\n"
    )
    output = io.StringIO()

    replay_transcript(journal, color=False, pygments_style=None, stream=output)

    assert "private-body" not in output.getvalue()
    assert "visible answer" in output.getvalue()


@pytest.mark.parametrize(
    "fragment", ['{"secret":"private-body"}', "<unknown>private-body</unknown>"]
)
def test_replay_summarizes_unframed_data_and_preserves_later_response(
    tmp_path, fragment
):
    journal = tmp_path / "prefix.log"
    journal.write_text(fragment + "\n<response>visible answer</response>")
    output = io.StringIO()

    replay_transcript(journal, color=False, pygments_style=None, stream=output)

    assert "private-body" not in output.getvalue()
    assert "visible answer" in output.getvalue()


def merged_styles(text):
    """The text without style codes that repeat the style already set.

    Text streamed in pieces is styled piece by piece, so one run of a
    single style can carry the same code more than once.
    """
    pieces = []
    current = None
    position = 0
    for match in _STYLE.finditer(text):
        pieces.append(text[position : match.start()])
        if match.group() != current:
            pieces.append(match.group())
            current = match.group()
        position = match.end()
    pieces.append(text[position:])
    return "".join(pieces)


@pytest.fixture
def tools(tmp_path):
    return ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )


@pytest.mark.parametrize("name", ["fs", "run", "json_query"])
@pytest.mark.parametrize("expectation", ['{"expected_lines">80}', None, [], 7])
@pytest.mark.parametrize("replay", [True, False])
def test_invalid_expectation_remains_visible_without_stopping_rendering(
    tmp_path, tools, name, expectation, replay
):
    arguments = {
        "key": "bad-expect",
        "expect": expectation,
        "ops": [{"key": "inspect-file", "op": "read", "path": "a.txt"}],
        "command": ["echo", "unused"],
    }
    document = (
        call_message(name, json.dumps(arguments))
        + "\n<response>Still rendering.</response>\n"
    )
    output = io.StringIO()
    if replay:
        journal = tmp_path / "prefix.log"
        journal.write_text(document)
        replay_transcript(
            journal,
            color=True,
            pygments_style=None,
            stream=output,
            tool_resolver=tools.find_tool,
        )
        assert journal.read_text() == document
    else:
        with XmlTerminalFilter(
            color=True,
            pygments_style=None,
            stream=output,
            tool_resolver=tools.find_tool,
        ) as renderer:
            renderer.feed(document)

    shown = merged_styles(output.getvalue())
    assert "expect=" in shown
    if isinstance(expectation, str):
        assert expectation not in shown
        assert "details omitted" in shown
    assert "Still rendering." in shown
    assert not (tmp_path / "a.txt").exists()


@pytest.mark.parametrize("name", ["fs", "run", "json_query"])
@pytest.mark.parametrize(
    "arguments",
    [None, [], 7, "wrong", {"ops": None}, {"ops": "wrong"}, {"ops": [None]}],
)
def test_malformed_call_arguments_do_not_break_journal_replay(
    tmp_path, tools, name, arguments
):
    journal = tmp_path / "prefix.log"
    journal.write_text(
        call_message(name, json.dumps(arguments))
        + "\n<response>After invalid call.</response>\n"
    )
    output = io.StringIO()
    replay_transcript(
        journal,
        color=True,
        pygments_style=None,
        stream=output,
        tool_resolver=tools.find_tool,
    )

    shown = merged_styles(output.getvalue())
    assert name in shown
    assert "After invalid call." in shown


def test_invalid_json_call_hides_payload_and_recovers(tools):
    arguments = '{"ops": [unfinished'
    output = io.StringIO()
    with XmlTerminalFilter(
        color=True,
        pygments_style=None,
        stream=output,
        tool_resolver=tools.find_tool,
    ) as renderer:
        renderer.feed(call_message("fs", arguments))
        renderer.feed("<response>Recovered.</response>")

    assert arguments not in output.getvalue()
    assert "invalid" in output.getvalue()
    assert "Recovered." in output.getvalue()


@pytest.mark.parametrize("name", ["fs", "run"])
def test_bad_expectation_is_still_rejected_without_side_effects(
    tmp_path, tools, name, session_runner
):
    destination = tmp_path / "not-created"
    arguments = {
        "key": "bad-expect",
        "expect": '{"expected_lines">80}',
        "ops": [
            {
                "key": "must-not-write",
                "op": "patch",
                "document": (
                    "*** Begin Patch\n*** Add File: not-created\n"
                    "+bad\n*** End Patch\n"
                ),
            }
        ],
        "command": ["touch", str(destination)],
    }
    model = ToolRoundsModel([tool_call("bad", name, arguments)])
    _, conversation, _ = session_runner(
        "test\n/exit\n", model, tool_client=tools
    )
    result = next(
        json.loads(item["output"])
        for item in json.loads(conversation)
        if item.get("call_id") == "bad" and "output" in item
    )

    assert "expect" in result["error"]
    assert not destination.exists()
