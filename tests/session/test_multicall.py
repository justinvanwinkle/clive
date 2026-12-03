import io
import json
import queue
from copy import deepcopy
from pathlib import Path

import pytest

from clive.constants import PARALLEL_TOOL_ALIAS
from clive.constants import PARALLEL_TOOL_NAME
from clive.editing.undo import UndoManager
from clive.providers.context import portable_context
from clive.session.loop import AiSession
from clive.session.multicall import expand_multicalls
from clive.session.multicall import parallel_definition
from clive.session.rendering import replay_transcript
from clive.session.subagents import SubagentTools
from clive.tools.result import ToolResult
from clive.tools.server import ToolClient
from clive.tools.tool import AICallableTool
from clive.tools.tool import Invocation
from clive.worker_thread import Shutdown
from tests.session.test_builtin_tools_e2e import _model
from tests.session.test_builtin_tools_e2e import _run
from tests.session.test_builtin_tools_e2e import ai_server
from tests.session.test_loop import EmptyToolClient
from tests.session.test_loop import tool_call
from tests.session.test_loop import ToolRoundsModel
from tests.session.test_subagents import AgentModel
from tests.session.test_subagents import Resources
from tests.session.test_subagents import Tools
from tests.tool_server import make_builtin_server

pytest_plugins = ("tests.session.test_loop",)


def entry(name, **parameters):
    return {"recipient_name": name, "parameters": parameters}


def wrapper(*entries, name=PARALLEL_TOOL_ALIAS, call_id="batch"):
    return tool_call(call_id, name, {"tool_uses": list(entries)})


@pytest.mark.parametrize("name", [PARALLEL_TOOL_NAME, PARALLEL_TOOL_ALIAS])
def test_nested_wrappers_flatten_in_order_without_mutating_source(name):
    first = entry("functions.fs", key="first")
    second = entry("run", key="second", background=True)
    third = entry("fs", key="third")
    nested = entry(
        f"functions.{name}",
        tool_uses=[second, entry(PARALLEL_TOOL_ALIAS, tool_uses=[third])],
    )
    native = tool_call("native", "fs", {"key": "fourth"})
    items = [wrapper(first, nested, name=name), native]
    original = deepcopy(items)
    tools = [parallel_definition(), {"name": "fs"}, {"name": "run"}]
    records, audit = expand_multicalls(items, tools, [])

    expanded = [record.item for record in records]
    assert all(record.rejection is None for record in records)
    assert audit == [original[0]]
    assert items == original
    assert expanded[-1] == native
    assert [item["name"] for item in expanded] == ["fs", "run", "fs", "fs"]
    assert [json.loads(item["arguments"])["key"] for item in expanded] == [
        "first",
        "second",
        "third",
        "fourth",
    ]
    assert len({item["call_id"] for item in expanded}) == 4
    assert all(item["call_id"] != "batch" for item in expanded)
    assert [record.arguments for record in records] == [
        json.loads(item["arguments"]) for item in expanded
    ]


def test_generated_ids_avoid_history_and_other_response_calls(monkeypatch):
    ids = iter(["old", "native", "batch", "fresh"])
    monkeypatch.setattr("clive.session.multicall.random_id", lambda: next(ids))
    native = tool_call("native", "fs", {})
    records, _ = expand_multicalls(
        [wrapper(entry("fs")), native],
        [parallel_definition(), {"name": "fs"}],
        [tool_call("old", "fs", {})],
    )
    assert all(record.rejection is None for record in records)
    assert [record.item["call_id"] for record in records] == ["fresh", "native"]
    assert records[0].arguments == {}


def test_generated_leaf_arguments_are_separate_from_provider_history():
    parameters = {"key": "original", "ops": [{"op": "read", "path": "a"}]}
    call = wrapper(entry("fs", **parameters))
    records, audit = expand_multicalls(
        [call], [parallel_definition(), {"name": "fs"}], []
    )

    assert records[0].rejection is None
    leaf = records[0].item
    arguments = records[0].arguments
    assert arguments == parameters
    arguments["ops"][0]["path"] = "/absolute/a"

    assert json.loads(leaf["arguments"]) == parameters
    original = json.loads(audit[0]["arguments"])["tool_uses"][0]
    assert original["parameters"] == parameters


@pytest.mark.parametrize(
    "arguments",
    [
        "{",
        None,
        [],
        {},
        {"tool_uses": []},
        {"tool_uses": "wrong"},
        {"tool_uses": [None]},
        {"tool_uses": [entry("fs")], "background": True},
        {"tool_uses": [{"recipient_name": "fs"}]},
        {"tool_uses": [{"recipient_name": "fs", "parameters": []}]},
        {"tool_uses": [entry(7)]},
        {"tool_uses": [entry("fs"), entry("not-offered")]},
        {"tool_uses": [entry("fs"), entry(PARALLEL_TOOL_ALIAS, tool_uses=[])]},
        {
            "tool_uses": [
                entry("fs"),
                entry(PARALLEL_TOOL_NAME, tool_uses=[entry("not-offered")]),
            ]
        },
    ],
)
def test_invalid_wrapper_rejects_all_leaves(arguments):
    call = tool_call("batch", PARALLEL_TOOL_ALIAS, arguments)
    records, audit = expand_multicalls(
        [call], [parallel_definition(), {"name": "fs"}], []
    )
    (record,) = records
    assert record.item["call_id"] == "batch"
    assert record.rejection
    assert audit == [call]
    assert record.item["name"] == PARALLEL_TOOL_NAME
    assert record.replay["arguments"] == "{}"
    if isinstance(arguments, dict):
        assert record.arguments == arguments
        assert record.problem is None
    else:
        assert record.problem == record.rejection


def test_wrapper_cannot_be_used_when_not_offered():
    records, _ = expand_multicalls([wrapper(entry("fs"))], [{"name": "fs"}], [])
    (record,) = records
    assert record.item["call_id"] == "batch"
    assert record.rejection == "multicall wrapper was not offered"


def test_excessive_json_nesting_is_a_recoverable_rejection():
    call = tool_call("batch", PARALLEL_TOOL_NAME, "[" * 10000 + "]" * 10000)
    records, _ = expand_multicalls([call], [parallel_definition()], [])
    assert records[0].rejection
    assert records[0].replay["arguments"] == "{}"


def test_exact_recipient_name_wins_over_functions_prefix():
    records, _ = expand_multicalls(
        [wrapper(entry("functions.inspect"))],
        [parallel_definition(), {"name": "functions.inspect"}],
        [],
    )
    assert records[0].rejection is None
    assert records[0].item["name"] == "functions.inspect"


@pytest.mark.parametrize("name", ["subagent", "ps", "kill", "ack", "run"])
def test_child_wrapper_cannot_restore_unavailable_tools(name):
    child = SubagentTools(Tools(), "read_only")
    tools = [*child.responses_tools(), parallel_definition()]
    records, _ = expand_multicalls(
        [wrapper(entry(PARALLEL_TOOL_ALIAS, tool_uses=[entry(name)]))],
        tools,
        [],
    )
    (record,) = records
    assert record.rejection


class RecordingTools(EmptyToolClient):
    def __init__(self):
        self.calls = []

    def entries(self):
        return [
            self.entry({"name": "inspect", "parameters": {"type": "object"}})
        ]

    def invoke(self, name, fields, inputs, cancel, output_path):
        key = inputs.key
        self.calls.append((name, key, inputs.cwd, fields.copy()))
        if key == "fail":
            message = "intentional tool failure"
            raise ValueError(message)
        return ToolResult(f"observed {key}")


def assert_inspections(tools, keys):
    assert [(name, key) for name, key, _, _ in tools.calls] == [
        ("inspect", key) for key in keys
    ]
    for _, _, cwd, values in tools.calls:
        assert values == {}
        directory = Path(cwd)
        assert directory.is_absolute()
        assert directory.is_dir()


@pytest.mark.parametrize("wrapped", [False, True])
def test_wrapped_and_native_calls_share_dispatch_and_recovery(
    session_runner, wrapped
):
    leaves = [inspection(key) for key in ("first", "fail", "last")]
    calls = (
        [wrapper(leaves[0], entry(PARALLEL_TOOL_ALIAS, tool_uses=leaves[1:]))]
        if wrapped
        else [
            tool_call(str(index), leaf["recipient_name"], leaf["parameters"])
            for index, leaf in enumerate(leaves)
        ]
    )
    tools = RecordingTools()
    model = ToolRoundsModel(calls)
    _, conversation, prefix = session_runner(
        "inspect\n/exit\n", model, tool_client=tools
    )
    items = json.loads(conversation)
    results = [
        item for item in items if item.get("type") == "function_call_output"
    ]
    calls = [item for item in items if item.get("type") == "function_call"]
    assert [key for _, key, _, _ in tools.calls] == ["first", "fail", "last"]
    assert len(model.inputs) == 2
    assert [result["call_id"] for result in results] == [
        call["call_id"] for call in calls
    ]
    assert results[0]["output"] == "observed first"
    assert "intentional tool failure" in results[1]["output"]
    assert results[2]["output"] == "observed last"
    assert portable_context(model.inputs[1])
    if wrapped:
        assert b"Original multicall:" in prefix
        assert PARALLEL_TOOL_ALIAS not in conversation


@pytest.mark.parametrize("color", [False, True])
def test_nested_invalid_entry_prevents_partial_submission(
    session_runner, color
):
    tools = RecordingTools()
    model = ToolRoundsModel([
        wrapper(
            inspection("must-not-run"),
            entry(PARALLEL_TOOL_ALIAS, tool_uses=[entry("unavailable")]),
        ),
        tool_call(
            "native", "inspect", inspection("still-usable")["parameters"]
        ),
    ])
    output, conversation, _ = session_runner(
        "inspect\n/exit\n", model, tool_client=tools, color=color
    )
    assert_inspections(tools, ["still-usable"])
    assert "tool was not offered: unavailable" in conversation
    assert "tool was not offered: unavailable" in output
    assert '"error"' not in output
    assert '"tool_uses"' not in output
    assert len(model.inputs) == 2


@pytest.mark.parametrize("color", [False, True])
def test_multicall_uses_tool_presentation_live_and_in_replay(
    tmp_path, session_runner, color
):
    class PresentedTool(AICallableTool):
        def __init__(self):
            super().__init__(
                "inspect_custom",
                "Inspect with a custom presentation.",
                {
                    "type": "object",
                    "properties": {"payload": {"type": "object"}},
                },
            )

        def invocations(self, arguments):
            return (Invocation(arguments["key"], ("custom-presenter",)),)

        def from_dict(self, fields, inputs):
            return PresentedTool()

        def execute(self, cancel=None, output_path=None):
            return ToolResult("inspection completed")

    tool = PresentedTool()
    client = ToolClient(
        make_builtin_server(
            tmp_path, UndoManager(tmp_path / "undo"), extra_tools=(tool,)
        )
    )
    model = ToolRoundsModel([
        wrapper(
            entry(
                "inspect_custom",
                key="inspect",
                payload={"nested": "opaque-content"},
                expect={"expected_bytes": 10000},
            )
        )
    ])
    live, _conversation, _prefix = session_runner(
        "inspect\n/exit\n", model, tool_client=client, color=color
    )
    replay = io.StringIO()
    replay_transcript(
        tmp_path / "prefix.log",
        color=color,
        pygments_style="one-dark",
        stream=replay,
        tool_resolver=client.find_tool,
    )

    assert "custom-presenter" in live
    assert "custom-presenter" in replay.getvalue()
    assert "opaque-content" not in live
    assert "opaque-content" not in replay.getvalue()


def test_interrupted_batch_repairs_remaining_calls_without_reexecution(
    session_runner,
):
    class InterruptingTools(RecordingTools):
        def invoke(self, name, fields, inputs, cancel, output_path):
            super().invoke(name, fields, inputs, cancel, output_path)
            raise KeyboardInterrupt

    tools = InterruptingTools()
    model = ToolRoundsModel([wrapper(inspection("first"), inspection("last"))])
    _, conversation, _ = session_runner(
        "inspect\nresume\n/exit\n", model, tool_client=tools
    )
    assert_inspections(tools, ["first"])
    results = [
        item
        for item in json.loads(conversation)
        if item.get("type") == "function_call_output"
    ]
    assert len(results) == 2
    assert all("did not complete" in item["output"] for item in results)
    assert len(model.inputs) == 2


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_nested_wrapper_runs_through_provider_wire(
    protocol, tmp_path, monkeypatch
):
    tools = RecordingTools()

    def check(output):
        assert output == "observed last"

    plans = [
        (
            PARALLEL_TOOL_NAME,
            {
                "tool_uses": [
                    inspection("first", "functions.inspect"),
                    entry(PARALLEL_TOOL_ALIAS, tool_uses=[inspection("last")]),
                ]
            },
            check,
        )
    ]
    with ai_server(protocol, plans) as endpoint:
        _run(tmp_path, _model(protocol, endpoint), tools, None, monkeypatch)
    assert_inspections(tools, ["first", "last"])


def inspection(key, recipient="inspect"):
    return entry(recipient, key=key, expect={"expected_bytes": 10000})


class LaunchModel(ToolRoundsModel):
    supports_tools = True

    def __init__(self):
        super().__init__([
            wrapper(
                entry(
                    "functions.subagent",
                    task="first",
                    key="first",
                    expect={"expected_bytes": 10000},
                ),
                entry(
                    PARALLEL_TOOL_ALIAS,
                    tool_uses=[
                        entry(
                            "functions.subagent",
                            task="second",
                            key="second",
                            expect={"expected_bytes": 10000},
                        )
                    ],
                ),
            )
        ])
        self.started = queue.Queue()

    def fork(self, *, model, reasoning_effort, prompt_cache_key=None):
        child = StartedChild(self.started)
        child.model = model
        child.reasoning_effort = reasoning_effort
        return child

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        if self.inputs:
            # Both children must enter their first request before the parent
            # produces another response. Queue waits are bounded, not sleeps.
            first = self.started.get(timeout=3)
            second = self.started.get(timeout=3)
            assert first is not second
        return super().stream_response(
            input_items, tools=tools, cancel=cancel, instructions=instructions
        )


class StartedChild(AgentModel):
    def __init__(self, started):
        super().__init__()
        self.started = started

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        if not self.inputs:
            self.started.put(self)
        return super().stream_response(
            input_items, tools=tools, cancel=cancel, instructions=instructions
        )


def test_nested_wrapper_launches_both_agents_in_one_round(
    session_owner, session_runner
):
    model = LaunchModel()
    with Shutdown() as shutdown:
        resources = Resources(shutdown)

        def session(client, history):
            return AiSession(
                "primary",
                client,
                history,
                primary=True,
                tool_client=Tools(),
                subagent_resources=resources,
                owner=session_owner,
            )

        _, conversation, _ = session_runner(
            "launch\n/exit\n",
            model,
            ai_session_factory=session,
            tool_client=Tools(),
        )
    items = json.loads(conversation)
    results = [
        json.loads(item["output"])
        for item in items
        if item.get("type") == "function_call_output"
    ]
    assert len(model.inputs) == 2
    assert len(results) == 2
    assert all(result["status"] == "running" for result in results)
    assert len({result["agent_id"] for result in results}) == 2
