import io
import json
import re
import sys
from contextlib import redirect_stdout
from xml.parsers import expat

import pytest

from clive.auth import NotAuthenticated
from clive.editing.undo import UndoManager
from clive.providers.http import HttpError
from clive.session.loop import AiSession
from clive.session.loop import execute_line
from clive.session.loop import HELP
from clive.session.loop import NewSessionRequested
from clive.session.loop import RestartRequested
from clive.session.loop import run_session
from clive.tools.server import BuiltinToolServer
from clive.tools.server import ToolClient
from clive.tools.shell import DEFAULT_SHELL_TIMEOUT_SECONDS

TEST_USAGE = {
    "input_tokens": 1,
    "output_tokens": 1,
    "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
}


class FakeAuth:
    is_authenticated = True


class FakeModel:
    auth = FakeAuth()
    provider = "codex"
    model = "test-model"

    def __init__(self, *responses, usage=TEST_USAGE):
        self._responses = iter(responses)
        self.inputs = []
        self._usage = usage

    def stream_response(self, input_items, tools=None, cancel=None):
        self.inputs.append(json.loads(json.dumps(input_items)))
        deltas = next(self._responses)

        def stream():
            yield from deltas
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


class ToolModel(FakeModel):
    def stream_response(self, input_items, tools=None, cancel=None):
        self.inputs.append(json.loads(json.dumps(input_items)))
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
                        ]
                    }),
                }
            ],
            "usage": TEST_USAGE,
        }

    def _final(self):
        text = "<response>done</response>"
        yield text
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


@pytest.fixture
def session_runner(monkeypatch, tmp_path):
    def run(terminal_input, model, **options):
        output = io.StringIO()
        conversation = io.StringIO()
        monkeypatch.setattr(sys, "stdin", io.StringIO(terminal_input))
        with (tmp_path / "prefix.log").open("w+b") as prefix:
            with redirect_stdout(output):
                run_session(
                    io.StringIO(),
                    prefix,
                    io.StringIO(),
                    conversation,
                    model,
                    tmp_path,
                    "codex",
                    "test-model",
                    quiet=True,
                    color=options.get("color", False),
                    tool_client=options.get("tool_client"),
                )
        prefix_bytes = (tmp_path / "prefix.log").read_bytes()
        return output.getvalue(), conversation.getvalue(), prefix_bytes

    return run


def test_tool_round_runs_and_feeds_result_back(session_runner, tmp_path):
    model = ToolModel()
    server = BuiltinToolServer(
        tmp_path,
        UndoManager(tmp_path / "undo"),
        tmp_path,
        shell_timeout_seconds=DEFAULT_SHELL_TIMEOUT_SECONDS,
    )

    output, conversation, prefix = session_runner(
        "make it\n/exit\n", model, tool_client=ToolClient(server), color=True
    )

    assert (tmp_path / "made.txt").read_text() == "hello\n"
    assert "function_call_output" in conversation
    assert "Created made.txt" in re.sub(r"\x1b\[[0-9;]*m", "", output)
    assert b"<diff>" in prefix


def test_stream_failure_returns_to_prompt(session_runner):
    class Flaky(FakeModel):
        def stream_response(self, input_items, tools=None, cancel=None):
            if self.inputs:
                return super().stream_response(input_items)
            self.inputs.append(input_items)

            def fail():
                yield "<response>partial"
                raise HttpError(500, "failed")

            return fail()

    output, conversation, _ = session_runner(
        "first\nsecond\n/exit\n", Flaky(("<response>ok</response>",))
    )

    assert "request failed" in output
    assert "<user>second</user>" in conversation


def test_unclassified_turn_failure_returns_to_prompt(session_runner):
    class Flaky(FakeModel):
        def stream_response(self, input_items, tools=None, cancel=None):
            if self.inputs:
                return super().stream_response(input_items)
            self.inputs.append(input_items)

            def fail():
                yield from ()
                message = "response failed: server is overloaded"
                raise RuntimeError(message)

            return fail()

    output, conversation, _ = session_runner(
        "first\nsecond\n/exit\n", Flaky(("<response>ok</response>",))
    )

    assert "turn failed: response failed: server is overloaded" in output
    assert "<user>second</user>" in conversation


def test_authentication_failure_returns_to_prompt(session_runner):
    class SignedOut(FakeModel):
        def stream_response(self, input_items, tools=None, cancel=None):
            message = "sign in"
            raise NotAuthenticated(message)

    output, _, _ = session_runner("question\n/exit\n", SignedOut())

    assert "sign in" in output


def test_restart_signal_has_no_output(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "stdin", io.StringIO("/restart\n"))
    output = io.StringIO()
    with (
        (tmp_path / "prefix.log").open("w+b") as prefix,
        redirect_stdout(output),
        pytest.raises(RestartRequested),
    ):
        run_session(
            io.StringIO(),
            prefix,
            io.StringIO(),
            io.StringIO(),
            FakeModel(),
            tmp_path,
            "codex",
            "model",
            quiet=True,
            color=False,
        )

    assert output.getvalue() == ""


def test_new_session_signal_has_no_output(monkeypatch, tmp_path):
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
            io.StringIO(),
            FakeModel(),
            tmp_path,
            "codex",
            "model",
            quiet=True,
            color=False,
        )

    assert output.getvalue() == ""


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("hello", (True, ())),
        ("/help", (True, HELP)),
        ("/clear", (True, ("\x1b[2J\x1b[H",))),
        ("/exit", (False, ())),
        ("help", (True, ())),
        ("clear", (True, ())),
        ("exit", (True, ())),
    ],
)
def test_builtin_commands(line, expected):
    assert execute_line(line) == expected


def test_conversation_prefix_is_byte_exact(session_runner):
    model = FakeModel(("<response>first</response>",))

    _, conversation, prefix = session_runner("caf\u00e9\n/exit\n", model)

    assert b"<user>caf\xc3\xa9</user>\n" in prefix
    first_item = json.loads(conversation.splitlines()[0])
    assert first_item["content"][0]["text"] == "<user>caf\u00e9</user>"


def test_usage_is_written_only_to_meta_by_default(monkeypatch, tmp_path):
    usage = {
        "input_tokens": 10,
        "output_tokens": 2,
        "input_tokens_details": {"cached_tokens": 5, "cache_write_tokens": 1},
    }
    model = FakeModel(("<response>answer</response>",), usage=usage)
    monkeypatch.setattr(sys, "stdin", io.StringIO("question\n/exit\n"))
    meta = io.StringIO()
    with (tmp_path / "prefix.log").open("w+b") as prefix:
        run_session(
            io.StringIO(),
            prefix,
            meta,
            io.StringIO(),
            model,
            tmp_path,
            "codex",
            "model",
            quiet=True,
            color=False,
        )
        assert b'meta="true"' not in prefix.read()
    meta_item = json.loads(meta.getvalue())
    assert 'meta="true"' in meta_item["content"][0]["text"]


def test_restored_conversation_is_sent_with_next_prompt(monkeypatch, tmp_path):
    previous = {
        "role": "user",
        "content": [{"type": "input_text", "text": "<user>before</user>"}],
    }
    model = FakeModel(("<response>continued</response>",))
    output = io.StringIO()
    conversation = io.StringIO()
    prefix_path = tmp_path / "restored.log"
    monkeypatch.setattr(sys, "stdin", io.StringIO("after\n/exit\n"))
    with prefix_path.open("w+b") as prefix, redirect_stdout(output):
        run_session(
            io.StringIO(),
            prefix,
            io.StringIO(),
            conversation,
            model,
            prefix_path.parent,
            "codex",
            "model",
            quiet=True,
            color=False,
            initial_conversation=[previous],
        )
    assert model.inputs[0][0] == previous


def test_no_color_displays_model_xml_unchanged(session_runner):
    response = "<response>hello &amp; goodbye</response>"
    output, _, _ = session_runner(
        "question\n/exit\n", FakeModel((response,)), color=False
    )
    assert response in output


def test_colorized_model_output_has_no_xml_label(session_runner):
    response = ('<response><span color="#A0A0A0">hello</span></response>',)
    output, _, _ = session_runner(
        "question\n/exit\n", FakeModel(response), color=True
    )
    assert "\x1b[" in output
    assert "<response>" not in output


def test_empty_input_does_not_call_model(session_runner):
    model = FakeModel()
    session_runner("\n/exit\n", model)
    assert model.inputs == []


def test_named_prefix_routes_to_an_independent_ai(monkeypatch, tmp_path):
    primary = FakeModel()
    reviewer = FakeModel(("<response>reviewed</response>",))
    primary_log = io.StringIO()
    reviewer_log = io.StringIO()
    sessions = [
        AiSession("primary", primary, primary_log, primary=True),
        AiSession("reviewer", reviewer, reviewer_log, primary=False),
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
            primary_log,
            primary,
            tmp_path,
            "codex",
            "test-model",
            quiet=True,
            color=False,
            ai_sessions=sessions,
        )

    assert primary.inputs == []
    assert reviewer.inputs[0][0]["content"][0]["text"] == (
        "<user>check this</user>"
    )
    assert primary_log.getvalue() == ""
    assert "check this" in reviewer_log.getvalue()
    assert "<clive>reviewer:</clive>" in output.getvalue()


def test_status_lists_primary_and_secondary_ais(monkeypatch, tmp_path):
    primary = FakeModel()
    reviewer = FakeModel()
    sessions = [
        AiSession("lead", primary, io.StringIO(), primary=True),
        AiSession("reviewer", reviewer, io.StringIO(), primary=False),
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
            io.StringIO(),
            primary,
            tmp_path,
            "codex",
            "test-model",
            quiet=True,
            color=False,
            ai_sessions=sessions,
        )

    assert "lead (primary) codex/test-model: authenticated" in output.getvalue()
    assert "reviewer codex/test-model: authenticated" in output.getvalue()


class ReasoningModel(FakeModel):
    """Emits the item kinds a reasoning model actually returns.

    The second reasoning item carries only an encrypted payload, which
    streams nothing and so is the case a transcript most easily loses.
    """

    def stream_response(self, input_items, tools=None, cancel=None):
        self.inputs.append(json.loads(json.dumps(input_items)))

        def stream():
            yield "<reasoning>weighing options</reasoning>\n"
            yield "<response>done</response>"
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
                        "content": [
                            {
                                "type": "output_text",
                                "text": "<response>done</response>",
                            }
                        ],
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

    items = [json.loads(line) for line in conversation.splitlines()]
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
    session_runner, tmp_path
):
    model = ToolModel()
    server = BuiltinToolServer(
        tmp_path,
        UndoManager(tmp_path / "undo"),
        tmp_path,
        shell_timeout_seconds=DEFAULT_SHELL_TIMEOUT_SECONDS,
    )

    _, _, prefix = session_runner(
        "make it\n/exit\n", model, tool_client=ToolClient(server)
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
    assert '<call name="fs">' in output
    assert b'<call name="fs">' in prefix
    assert len(model.inputs) == 1
