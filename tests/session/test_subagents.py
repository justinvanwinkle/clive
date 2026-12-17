import io
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from clive.constants import COMPACTION_SUMMARY_PREFIX
from clive.directories import DirectoryState
from clive.editing.undo import UndoManager
from clive.providers.http import Cancellation
from clive.providers.http import RequestCancelled
from clive.session import background as background_module
from clive.session.background import BackgroundJobWorker
from clive.session.background import BackgroundWork
from clive.session.conversation import ConversationHistory
from clive.session.exchange import prepare_exchange
from clive.session.info import SessionInfo
from clive.session.info import SessionInfoTool
from clive.session.journal import HistoryStore
from clive.session.loop import _run_agent
from clive.session.loop import _run_session_loop
from clive.session.loop import AiSession
from clive.session.loop import SessionAis
from clive.session.loop import SessionTimeouts
from clive.session.loop import SessionTools
from clive.session.subagents import AgentCancellation
from clive.session.subagents import ForkClient
from clive.session.subagents import ForkRequest
from clive.session.subagents import recover_subagents
from clive.session.subagents import SeedGate
from clive.session.subagents import SubagentTool
from clive.session.subagents import SubagentTools
from clive.session.subagents import ToolRoundBudget
from clive.session.tool_retention import RetentionTool
from clive.session.usage import UsageLedger
from clive.terminal.output import PlainSessionOutput
from clive.tools.result import ToolResult
from clive.tools.server import ToolClient
from clive.worker_thread import Shutdown
from tests.tool_server import execute_tool
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool
from tests.tool_server import TestToolClient


class Model:
    context_window = 1048576
    output_token_limit = None
    provider = "codex"
    model = "parent-model"
    reasoning_effort = None
    provider_limits = {}
    supports_ephemeral_tail = False

    def model_names(self):
        return ()

    def compaction_client(self):
        return self

    def close(self):
        pass

    def fork(self, *, model, reasoning_effort, prompt_cache_key=None):
        del prompt_cache_key
        child = Model()
        child.model = model
        child.reasoning_effort = reasoning_effort
        return child


def test_fork_detaches_input_from_parent_mutations():
    items = [{"role": "user", "content": [{"text": "original"}]}]
    parent = Model()
    fork = ForkRequest(parent, items, seed_poll_seconds=0.01)
    items[0]["content"][0]["text"] = "changed"
    parent.model = "later-model"

    assert fork.items()[0]["content"][0]["text"] == "original"
    assert fork.model == "parent-model"
    assert fork.client(fork.model).model == "parent-model"
    copy = fork.items()
    copy.clear()
    assert len(fork.items()) == 1


def test_same_model_needs_no_seed_and_changed_model_shares_gate():
    fork = ForkRequest(Model(), [], seed_poll_seconds=0.01)

    assert fork.seed(fork.model) is None
    assert fork.seed("other") is fork.seed("other")
    assert fork.seed("third") is not fork.seed("other")


def test_fork_only_converts_history_when_provider_changes():
    source = [
        {
            "type": "reasoning",
            "encrypted_content": "vendor-state",
            "summary": [{"type": "summary_text", "text": "Public evidence"}],
        }
    ]
    fork = ForkRequest(Model(), source, seed_poll_seconds=0.001)
    same_provider = fork.items("codex")
    assert same_provider == source
    different_provider = fork.items("anthropic")
    assert different_provider[0]["type"] == "message"
    assert different_provider[0]["content"][0]["text"] == (
        "Prior assistant reasoning summary:\nPublic evidence"
    )
    assert "vendor-state" not in json.dumps(different_provider)
    same_provider[0]["summary"].clear()
    assert fork.items("codex") == source


def test_seed_blocks_followers_until_first_response_completes():
    gate = SeedGate(0.01)
    first = Cancellation()
    assert gate.enter(first, 1) is True
    waiting = threading.Event()

    def follow():
        waiting.set()
        return gate.enter(Cancellation(), 1)

    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(follow)
        assert waiting.wait(1)
        assert not result.done()
        gate.finish(None)
        assert result.result(timeout=1) is False


def test_failed_seed_fails_followers_without_another_leader():
    gate = SeedGate(0.01)
    assert gate.enter(Cancellation(), 1)
    gate.finish("seed failed")

    with pytest.raises(RuntimeError, match="seed failed"):
        gate.enter(Cancellation(), 1)


def test_seed_wait_is_cancellable_and_bounded():
    gate = SeedGate(0.01)
    assert gate.enter(Cancellation(), 1)
    cancelled = Cancellation()
    cancelled.cancel()
    with pytest.raises(RequestCancelled):
        gate.enter(cancelled, 1)
    with pytest.raises(TimeoutError):
        gate.enter(Cancellation(), 0.001)


class Tools(TestToolClient):
    def __init__(self):
        self.calls = []

    def entries(self):
        return [
            self.entry({"name": name, "parameters": {}})
            for name in ("fs", "run")
        ]

    def invoke(self, name, fields, inputs, cancel, output_path):
        self.calls.append((name, fields.copy()))
        return ToolResult("done")


@pytest.mark.parametrize("op", ["read", "glob", "diagnostics"])
def test_read_only_allows_observation(op):
    peer = Tools()
    tools = SubagentTools(peer, "read_only")
    assert run_tool(tools, "fs", {"ops": [{"op": op}]}) == ToolResult("done")
    assert len(peer.calls) == 1


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("fs", {"ops": [{"op": "read"}, {"op": "patch"}]}),
        ("fs", {"ops": [{"op": "apply_lsp_edit", "proposal_id": "saved"}]}),
        ("run", {"command": ["echo", "hello"]}),
        ("remote_update", {}),
        ("subagent", {"task": "nested"}),
    ],
)
def test_read_only_rejects_effects_before_dispatch(name, arguments):
    peer = Tools()
    result = run_tool(SubagentTools(peer, "read_only"), name, arguments)
    assert result.failed
    assert "error" in json.loads(result.text)
    assert peer.calls == []


def test_workspace_access_still_rejects_recursive_delegation():
    peer = Tools()
    tools = SubagentTools(peer, "workspace")
    assert run_tool(tools, "run", {}) == ToolResult("done")
    rejected = run_tool(tools, "subagent", {})
    assert rejected.failed
    assert "error" in json.loads(rejected.text)
    assert len(peer.calls) == 1


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("retry", [False, True])
def test_subagent_returns_only_terminal_answer(tmp_path, empty, retry):
    class ProgressAgent(AgentModel):
        def stream_response(self, *args, **kwargs):
            response = yield from super().stream_response(*args, **kwargs)
            progress = {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Working."}],
            }
            if len(self.inputs) == 1:
                response["output"].insert(0, progress)
            elif retry and len(self.inputs) == 2:
                progress["phase"] = "commentary"
                response["output"] = [progress]
            elif empty:
                response["output"] = []
            else:
                progress["phase"] = "commentary"
                response["output"].insert(0, progress)
            return response

    model = ProgressAgent()

    def run():
        with Shutdown() as shutdown:
            return _run_agent(
                model,
                SubagentTools(Tools(), "workspace"),
                [],
                "inspect",
                tmp_path,
                AgentCancellation(),
                UsageLedger(tmp_path / "meta.jsonl", io.StringIO()),
                3,
                "workspace",
                shutdown=shutdown,
                directory_state=DirectoryState(tmp_path),
                round_budget=ToolRoundBudget(3),
            )

    if empty:
        with pytest.raises(RuntimeError, match="without a final response"):
            run()
    else:
        assert run() == "Read the file: evidence."
    assert len(model.inputs) == (3 if retry else 2)


class AgentModel(Model):
    supports_tools = True
    supports_cache_upgrade = False
    auth = None
    reasoning_effort = None
    provider_limits = {}

    def model_names(self):
        return ()

    def __init__(self):
        self.children = []
        self.inputs = []
        self.catalogs = []
        self._lock = threading.Lock()

    def fork(self, *, model, reasoning_effort, prompt_cache_key=None):
        del prompt_cache_key
        child = AgentModel()
        child.model = model
        child.reasoning_effort = reasoning_effort
        with self._lock:
            self.children.append(child)
        return child

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def _record_input(self, input_items, instructions):
        items = list(input_items)
        if instructions:
            items.insert(
                0,
                {
                    "role": "developer",
                    "content": [{"type": "input_text", "text": instructions}],
                },
            )
        self.inputs.append(json.loads(json.dumps(items)))

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        del cancel
        self._record_input(input_items, instructions)
        self.catalogs.append(json.loads(json.dumps(tools)))
        if len(self.inputs) == 1:
            output = [
                {
                    "type": "function_call",
                    "call_id": "read-one",
                    "name": "fs",
                    "arguments": json.dumps({
                        "ops": [{"key": "read", "op": "read", "path": "a.txt"}],
                        "expect": {"expected_bytes": 10000},
                    }),
                }
            ]
        else:
            text = "Read the file: evidence."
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
                "input_tokens": 100,
                "output_tokens": 10,
                "input_tokens_details": {"cached_tokens": 90},
            },
        }


def test_child_compacts_during_unlimited_tool_rounds(tmp_path):
    class LongRunningModel(AgentModel):
        def stream_response(
            self, input_items, tools=None, cancel=None, *, instructions=None
        ):
            del cancel
            if tools is None:
                yield from ()
                return {
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "Earlier work summarized.",
                                }
                            ],
                        }
                    ]
                }
            self._record_input(input_items, instructions)
            if len(self.inputs) <= 26:
                output = [
                    {
                        "type": "function_call",
                        "call_id": f"read-{len(self.inputs)}",
                        "name": "fs",
                        "arguments": "{}",
                    }
                ]
            else:
                output = [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {"type": "output_text", "text": "Finished."}
                        ],
                    }
                ]
            yield from ()
            return {
                "output": output,
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 1,
                    "input_tokens_details": {"cached_tokens": 0},
                },
            }

    directory = tmp_path / "child"
    directory.mkdir()
    model = LongRunningModel()
    ledger = UsageLedger(directory / "meta.jsonl", io.StringIO())
    initial = [
        {"role": "user", "content": [{"type": "input_text", "text": "old"}]},
        {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "old answer " * 100}],
        },
        {"role": "user", "content": [{"type": "input_text", "text": "new"}]},
    ]
    with Shutdown() as shutdown:
        result = _run_agent(
            model,
            SubagentTools(Tools(), "workspace"),
            initial,
            "Work through the calls",
            directory,
            AgentCancellation(),
            ledger,
            0,
            "workspace",
            shutdown=shutdown,
            compaction_config={
                "target_tokens": 1,
                "trigger_tokens": 2,
                "output_reserve_tokens": 0,
                "input_reserve_tokens": 0,
                "max_chunk_tokens": 100,
            },
            compaction_shutdown_timeout=2,
            directory_state=DirectoryState(directory),
            round_budget=ToolRoundBudget(0),
        )

    assert result == "Finished."
    assert len(model.inputs) == 27
    assert any(
        COMPACTION_SUMMARY_PREFIX in str(item) for item in model.inputs[-1]
    )
    assert any(
        json.loads(line)["trigger"] == "automatic"
        for line in (directory / "compactions.jsonl").read_text().splitlines()
    )


def test_subagent_launch_does_not_repeat_serialized_metadata(tmp_path):
    with Shutdown() as shutdown:
        tool = SubagentTool(
            Resources(shutdown),
            None,
            "primary",
            tmp_path,
            None,
            None,
            directory_state=DirectoryState(tmp_path),
        )
        result = {
            "id": "job",
            "agent_id": "child",
            "turn": 1,
            "status": "running",
            "output_file": "command_outputs/result.log",
        }
        presentation = tool.present(
            {"key": "investigate"}, ToolResult.from_details(result)
        )

    assert presentation.kind == "empty"


def test_subagent_launch_error_remains_readable(tmp_path):
    with Shutdown() as shutdown:
        tool = SubagentTool(
            Resources(shutdown),
            None,
            "primary",
            tmp_path,
            None,
            None,
            directory_state=DirectoryState(tmp_path),
        )
        presentation = tool.present(
            {"key": "investigate"}, ToolResult.error("launch cancelled")
        )

    assert presentation.kind == "error"
    assert presentation.key == "investigate"
    assert presentation.payload == "launch cancelled"


class Resources:
    def __init__(self, shutdown):
        self.shutdown = shutdown
        self.providers = frozenset({"codex", "anthropic", "custom"})
        self.settings = {
            "max_active": 4,
            "timeout_seconds": 5,
            "max_tool_rounds": 3,
            "seed_wait_seconds": 1,
            "seed_poll_seconds": 0.001,
        }
        self.compaction_config = None
        self.created = []
        self._lock = threading.Lock()
        self._startup_message = None

    def set_startup_message(self, message):
        self._startup_message = message

    def startup_message(self):
        if self._startup_message is None:
            return None
        return self._startup_message()

    def client(self, fork, provider, model, agent_id, *, owner):
        del agent_id
        child = fork.client(model, owner=owner)
        child.provider = provider
        return child

    def tools(self, model, directory, access, *, owner, cancel=None):
        del model, directory, access, owner, cancel
        tools = Tools()
        with self._lock:
            self.created.append(tools)
        return tools


@pytest.mark.parametrize("target", [None, "other-model"])
@pytest.mark.parametrize("parent_model", ["parent-model", "org/parent-model"])
def test_background_agent_runs_tools_with_forked_context_and_own_journal(
    tmp_path, capsys, target, parent_model
):
    source = AgentModel()
    source.model = parent_model
    prefix = [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "parent context"}],
        }
    ]
    complete = threading.Event()
    with Shutdown() as shutdown:
        resources = Resources(shutdown)
        background = BackgroundWork(
            tmp_path,
            shutdown,
            shutdown_timeout_seconds=1,
            max_jobs=4,
            notify=lambda _name: complete.set(),
        )
        ledger = UsageLedger(tmp_path / "meta.jsonl", io.StringIO())
        tool = SubagentTool(
            resources,
            background,
            "primary",
            tmp_path,
            _run_agent,
            ledger,
            directory_state=DirectoryState(tmp_path),
        )
        tool.capture(source, prefix)
        arguments = {"task": "Read a.txt"}
        if target is not None:
            arguments["model"] = target
        accepted = execute_tool(tool, arguments).details
        assert complete.wait(2)
        result = json.loads((tmp_path / accepted["output_file"]).read_text())

    assert result["status"] == "success"
    assert "Read the file" in result["result"]
    assert source.children[0].model == (target or source.model)
    first_request = source.children[0].inputs[0]
    inherited_position = first_request.index(prefix[0])
    assert str(tmp_path) in json.dumps(first_request[:inherited_position])
    assert first_request[inherited_position + 1]["role"] == "developer"
    assignment = first_request[inherited_position + 1]["content"][0]["text"]
    assert "perform only the assignment" in assignment
    catalogs = source.children[0].catalogs
    assert all(c == catalogs[0] for c in catalogs)
    assert {item["name"] for item in catalogs[0]} == {
        "fs",
        "run",
        "session_info",
        "tool_result_retention",
        "multi_tool_use_parallel",
        "pushd",
        "popd",
        "pwd",
    }
    assert resources.created[0].calls[0][0] == "fs"
    assert list((tmp_path / "agents").glob("*/conversation.jsonl"))
    assert list((tmp_path / "agents").glob("*/prefix.log"))
    assert ledger.totals(None)["input_tokens"] == 200
    assert capsys.readouterr().out == ""


def test_fork_client_does_not_release_changed_model_seed_at_first_delta():
    entered = threading.Event()
    release = threading.Event()

    class DelayedModel(AgentModel):
        def stream_response(
            self, input_items, tools=None, cancel=None, *, instructions=None
        ):
            del input_items, tools, cancel, instructions
            entered.set()
            yield {"type": "text", "text": "partial"}
            assert release.wait(1)
            return {"output": [], "usage": {}}

    fork = ForkRequest(Model(), [], seed_poll_seconds=0.001)
    leader = ForkClient(DelayedModel(), fork, "new", 1)
    stream = leader.stream_response([], cancel=Cancellation())
    assert next(stream) == {"type": "text", "text": "partial"}
    assert entered.is_set()

    def follow():
        return fork.seed("new").enter(Cancellation(), 1)

    with ThreadPoolExecutor(max_workers=1) as pool:
        follower = pool.submit(follow)
        assert not follower.done()
        release.set()
        with pytest.raises(StopIteration):
            next(stream)
        assert follower.result(timeout=1) is False


def test_fork_client_closing_seed_fails_waiters():
    class StreamingModel(AgentModel):
        def stream_response(
            self, input_items, tools=None, cancel=None, *, instructions=None
        ):
            del input_items, tools, cancel, instructions
            yield {"type": "text", "text": "partial"}

    fork = ForkRequest(Model(), [], seed_poll_seconds=0.001)
    client = ForkClient(StreamingModel(), fork, "new", 1)
    stream = client.stream_response([], cancel=Cancellation())
    assert next(stream) == {"type": "text", "text": "partial"}
    stream.close()
    with pytest.raises(RuntimeError, match="seed failed"):
        fork.seed("new").enter(Cancellation(), 1)


def test_fork_client_implements_llm_client_interface():
    class FullClient:
        context_window = 131072
        output_token_limit = 64000
        provider = "test-provider"
        model = "initial-model"
        auth = "test-auth"
        supports_tools = True
        supports_ephemeral_tail = False
        reasoning_effort = "high"
        provider_limits = {"limit": 100}
        entered = False
        exited = False

        def set_model(self, model):
            self.model = model

        def set_reasoning_effort(self, effort):
            self.reasoning_effort = effort

        def model_names(self):
            return ["m1", "m2"]

        def validate_response_format(self, fmt):
            if fmt == "bad":
                message = "bad format"
                raise ValueError(message)

        def fork(self, *, model, reasoning_effort, prompt_cache_key=None):
            del prompt_cache_key
            child = FullClient()
            child.model = model
            child.reasoning_effort = reasoning_effort
            return child

        def __enter__(self):
            self.entered = True
            return self

        def __exit__(self, error_type, error, traceback):
            self.exited = True

    inner = FullClient()
    fork = ForkRequest(inner, [], seed_poll_seconds=0.001)
    fork_client = ForkClient(inner, fork, "new-model", 1)

    assert fork_client.reasoning_effort == "high"
    assert fork_client.context_window == 131072
    assert fork_client.output_token_limit == 64000
    assert fork_client.provider_limits == {"limit": 100}
    assert fork_client.model_names() == ["m1", "m2"]

    fork_client.set_model("updated-model")
    assert fork_client.model == "updated-model"
    assert inner.model == "updated-model"

    fork_client.set_reasoning_effort("low")
    assert fork_client.reasoning_effort == "low"
    assert inner.reasoning_effort == "low"

    fork_client.validate_response_format("good")
    with pytest.raises(ValueError, match="bad format"):
        fork_client.validate_response_format("bad")

    child = fork_client.fork(model="child-model", reasoning_effort="medium")
    assert child.model == "child-model"
    assert child.reasoning_effort == "medium"

    with fork_client as client:
        assert client is fork_client
        assert inner.entered is True
    assert inner.exited is True


def test_subagent_tools_snapshot():
    peer = Tools()
    tools = SubagentTools(peer, "workspace")
    assert tools.snapshot() is tools


def test_request_snapshot_includes_background_reminder(tmp_path):
    class Completed:
        def reminder(self, name):
            return f"completed work for {name}"

    with Shutdown() as shutdown:
        ledger = UsageLedger(tmp_path / "meta.jsonl", io.StringIO())
        info = SessionInfoTool(SessionInfo(tmp_path, [], ledger))
        tool = SubagentTool(
            Resources(shutdown),
            Completed(),
            "parent",
            tmp_path,
            _run_agent,
            ledger,
            directory_state=DirectoryState(tmp_path),
        )
        tools = SessionTools(RetentionTool([]), info, subagent=tool)
        exchange = prepare_exchange(
            AgentModel(),
            tools.catalog(Tools()),
            tool,
            Completed(),
            "parent",
            [],
        )
        assert tool._registry.fork is not None
        assert tool._registry.fork.items()[-1]["content"][0]["text"] == (
            "completed work for parent"
        )
        assert exchange.items == tool._registry.fork.items()


def test_kill_before_child_work_releases_slot(tmp_path, monkeypatch):
    ready = threading.Event()
    proceed = threading.Event()
    completed = threading.Event()
    ran = threading.Event()

    class GatedWorker(BackgroundJobWorker):
        def work(self):
            ready.set()
            assert proceed.wait(5)
            super().work()

    def runner(*_args, **_kwargs):
        ran.set()
        return "done"

    monkeypatch.setattr(background_module, "BackgroundJobWorker", GatedWorker)
    with Shutdown() as shutdown:
        resources = Resources(shutdown)
        resources.settings["max_active"] = 1
        background = BackgroundWork(
            tmp_path,
            shutdown,
            shutdown_timeout_seconds=5,
            max_jobs=1,
            notify=lambda _name: completed.set(),
        )
        tool = SubagentTool(
            resources,
            background,
            "parent",
            tmp_path,
            runner,
            None,
            directory_state=DirectoryState(tmp_path),
        )
        tool.capture(AgentModel(), [])
        first = execute_tool(tool, {"task": "first"}).details
        try:
            assert ready.wait(5)
            background.kill("parent", first["id"])
        finally:
            proceed.set()
        assert completed.wait(5)
        assert not ran.is_set()
        assert tool._registry.active == 0
        assert (
            tool._registry.children[first["agent_id"]].status == "interrupted"
        )
        state = json.loads((tmp_path / first["output_file"]).read_text())
        assert state["status"] == "interrupted"
        completed.clear()
        assert not execute_tool(tool, {"task": "next"}).failed
        assert completed.wait(5)
        assert ran.is_set()


def test_agent_limit_and_kill_cancel_both_provider_and_tool_work(tmp_path):
    started = threading.Event()
    completed = threading.Event()

    def runner(*args, **kwargs):
        del kwargs
        cancellation = args[5]
        started.set()
        assert cancellation.http.wait(1)
        assert cancellation.shell.is_cancelled
        return "cancelled"

    with Shutdown() as shutdown:
        resources = Resources(shutdown)
        resources.settings["max_active"] = 1
        background = BackgroundWork(
            tmp_path,
            shutdown,
            shutdown_timeout_seconds=1,
            max_jobs=4,
            notify=lambda _name: completed.set(),
        )
        tool = SubagentTool(
            resources,
            background,
            "parent",
            tmp_path,
            runner,
            None,
            directory_state=DirectoryState(tmp_path),
        )
        tool.capture(AgentModel(), [])
        first = execute_tool(tool, {"task": "first"}).details
        assert started.wait(1)
        rejected = execute_tool(tool, {"task": "second"})
        assert rejected.failed
        background.kill("parent", first["id"])
        assert completed.wait(1)
        state = json.loads((tmp_path / first["output_file"]).read_text())
        assert state["status"] == "interrupted"
        assert tool._registry.active == 0


def test_restore_marks_running_children_interrupted_without_replay(tmp_path):
    for name, status in (("running", "running"), ("done", "success")):
        directory = tmp_path / "agents" / name
        directory.mkdir(parents=True)
        (directory / "agent.json").write_text(json.dumps({"status": status}))

    recover_subagents(tmp_path)

    running = json.loads((tmp_path / "agents/running/agent.json").read_text())
    done = json.loads((tmp_path / "agents/done/agent.json").read_text())
    assert running == {"status": "interrupted", "error": "session restarted"}
    assert done == {"status": "success"}


def test_one_shot_parent_receives_child_completion_before_exit(
    session_owner, tmp_path
):
    class Parent(AgentModel):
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
                        "call_id": "launch",
                        "name": "subagent",
                        "arguments": json.dumps({
                            "task": "read",
                            "key": "delegate",
                            "expect": {"expected_bytes": 10000},
                        }),
                    }
                ]
            else:
                text = "parent finished"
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

    prompts = iter(("delegate",))

    def read(_prompt):
        try:
            return next(prompts)
        except StopIteration:
            raise EOFError from None

    with Shutdown() as shutdown:
        parent = Parent()
        history = ConversationHistory(HistoryStore(tmp_path / "parent.jsonl"))
        ai = AiSession(
            "primary",
            parent,
            history,
            primary=True,
            tool_client=Tools(),
            subagent_resources=Resources(shutdown),
            owner=session_owner,
        )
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
            read_line=read,
            record_history=False,
            timeouts=SessionTimeouts(
                thread_shutdown_seconds=1,
                input_poll_seconds=0.001,
                cache_upgrade_seconds=270,
            ),
            shutdown=shutdown,
            show_process=False,
            wait_for_background=True,
            shell_cancel=Cancellation(),
            cancel=Cancellation(),
            output=PlainSessionOutput(sys.stdout),
            custom_commands={},
        )
        ai.close()
        history.close()

    assert len(parent.children) == 1
    assert len(parent.inputs) == 3
    assert "Background work completed" in json.dumps(parent.inputs[-1])


def test_workspace_agent_preserves_raw_command_output_bytes(tmp_path):
    class CommandModel(AgentModel):
        def stream_response(
            self, input_items, tools=None, cancel=None, *, instructions=None
        ):
            if self.inputs:
                stream = super().stream_response(
                    input_items, tools, cancel, instructions=instructions
                )
                return (yield from stream)
            self._record_input(input_items, instructions)
            return {
                "output": [
                    {
                        "type": "function_call",
                        "call_id": "raw",
                        "name": "run",
                        "arguments": json.dumps({
                            "key": "raw",
                            "command": [
                                sys.executable,
                                "-c",
                                (
                                    "import os; os.write(1, "
                                    "b'\\x1b[31mred\\x1b[0m')"
                                ),
                            ],
                            "expect": {
                                "expected_bytes": 4096,
                                "expected_time": 3,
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

    directory = tmp_path / "agent"
    directory.mkdir()
    server = make_builtin_server(
        tmp_path,
        UndoManager(directory / "undo", max_bytes=10000),
        directory,
        shell_timeout_seconds=3,
        json_query_command=lambda: ["jaq"],
        json_query_timeout_seconds=3,
        ripgrep_command=lambda: ["rg"],
        ripgrep_timeout_seconds=3,
        max_ripgrep_output_bytes=4096,
        max_read_bytes=4096,
        max_shell_output_bytes=4096,
    )
    with Shutdown() as shutdown:
        _run_agent(
            CommandModel(),
            SubagentTools(ToolClient(server), "workspace"),
            [],
            "print colored text",
            directory,
            AgentCancellation(),
            UsageLedger(directory / "meta.jsonl", io.StringIO()),
            3,
            "workspace",
            shutdown=shutdown,
            directory_state=DirectoryState(directory),
            round_budget=ToolRoundBudget(3),
        )

    outputs = list((directory / "command_outputs").glob("*.log"))
    assert len(outputs) == 1
    assert outputs[0].read_bytes() == b"\x1b[31mred\x1b[0m"


@pytest.mark.parametrize("provider", ["anthropic", "custom"])
def test_subagent_accepts_configured_provider_and_defaults_to_full_access(
    tmp_path, provider
):
    completed = threading.Event()
    observed = []

    def runner(model, tools, items, *args, **kwargs):
        del items, kwargs
        observed.append((model.provider, model.model, args[-1]))
        assert run_tool(tools, "run", {}) == ToolResult("done")
        return "reviewed"

    with Shutdown() as shutdown:
        resources = Resources(shutdown)
        background = BackgroundWork(
            tmp_path,
            shutdown,
            shutdown_timeout_seconds=1,
            max_jobs=4,
            notify=lambda _name: completed.set(),
        )
        tool = SubagentTool(
            resources,
            background,
            "parent",
            tmp_path,
            runner,
            None,
            directory_state=DirectoryState(tmp_path),
        )
        tool.capture(AgentModel(), [])
        result = execute_tool(
            tool, {"task": "review", "model": f"{provider}/org/model"}
        )
        assert not result.failed
        accepted = result.details
        assert completed.wait(2)
        state = json.loads((tmp_path / accepted["output_file"]).read_text())

    assert state["status"] == "success"
    assert state["provider"] == provider
    assert state["model"] == "org/model"
    assert observed == [(provider, "org/model", "workspace")]


@pytest.mark.parametrize("model", ["missing/model", "/model", "codex/"])
def test_subagent_rejects_invalid_target_before_launch(tmp_path, model):
    with Shutdown() as shutdown:
        tool = SubagentTool(
            Resources(shutdown),
            None,
            "parent",
            tmp_path,
            None,
            None,
            directory_state=DirectoryState(tmp_path),
        )
        tool.capture(AgentModel(), [])
        assert execute_tool(tool, {"task": "review", "model": model}).failed
        assert tool._registry.active == 0


def test_subagent_catalog_excludes_job_controls_and_background_fields():
    class FullTools(Tools):
        def entries(self):
            return [
                self.entry({
                    "name": name,
                    "parameters": {
                        "properties": {"background": {"type": "boolean"}}
                    },
                })
                for name in (
                    "run",
                    "remote_update",
                    "subagent",
                    "ps",
                    "kill",
                    "ack",
                )
            ]

    peer = FullTools()
    tools = SubagentTools(peer, "workspace")
    definitions = tools.responses_tools()
    assert {item["name"] for item in definitions} == {"run", "remote_update"}
    assert all(
        "background" not in item["parameters"]["properties"]
        for item in definitions
    )
    assert run_tool(tools, "remote_update", {}) == ToolResult("done")
    for name in ("subagent", "ps", "kill", "ack"):
        rejected = run_tool(tools, name, {})
        assert rejected.failed
        assert "error" in json.loads(rejected.text)
    rejected = run_tool(tools, "run", {"background": True})
    assert rejected.failed
    assert "error" in json.loads(rejected.text)
    assert peer.calls == [("remote_update", {})]


def test_seed_identity_includes_provider_and_tool_catalog():
    fork = ForkRequest(Model(), [], seed_poll_seconds=0.001)
    first = fork.seed("shared", provider="anthropic", tools=[{"name": "a"}])
    assert first is fork.seed(
        "shared", provider="anthropic", tools=[{"name": "a"}]
    )
    assert first is not fork.seed(
        "shared", provider="custom", tools=[{"name": "a"}]
    )
    assert first is not fork.seed(
        "shared", provider="anthropic", tools=[{"name": "b"}]
    )
    assert fork.seed(fork.model, provider="anthropic") is not None
