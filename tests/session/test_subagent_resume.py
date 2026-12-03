import io
import json
import queue
import threading
from pathlib import Path

import pytest

from clive.directories import DirectoryState
from clive.providers.http import RequestCancelled
from clive.session.background import BackgroundWork
from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.loop import _run_agent
from clive.session.subagents import SubagentTool
from clive.session.usage import UsageLedger
from clive.tools.result import ToolResult
from clive.worker_thread import Shutdown
from tests.session.test_subagents import AgentModel
from tests.session.test_subagents import Resources
from tests.session.test_subagents import Tools
from tests.tool_server import execute_tool


class RememberingTools(Tools):
    def __init__(self, owner):
        super().__init__()
        self.closed = threading.Event()
        owner.add(self)

    def close(self):
        self.closed.set()

    def invoke(self, name, fields, inputs, cancel, output_path):
        super().invoke(name, fields, inputs, cancel, output_path)
        return ToolResult(f"tool-state={len(self.calls)}")


class ResumeResources(Resources):
    def tools(self, model, directory, access, *, owner, cancel=None):
        del model, directory, access, cancel
        tools = RememberingTools(owner)
        with self._lock:
            self.created.append(tools)
        return tools


class ResumeModel(AgentModel):
    def __init__(self, entered, release):
        super().__init__()
        self.entered = entered
        self.release = release

    def fork(self, *, model, reasoning_effort, prompt_cache_key=None):
        del prompt_cache_key
        child = ResumeModel(self.entered, self.release)
        child.model = model
        child.reasoning_effort = reasoning_effort
        with self._lock:
            self.children.append(child)
        return child

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        self._record_input(input_items, instructions)
        self.catalogs.append(json.loads(json.dumps(tools)))
        assignment = next(
            item
            for item in reversed(input_items)
            if item.get("role") == "developer"
            and "Assignment:" in json.dumps(item)
        )
        if "block-until-cancel" in json.dumps(assignment):
            self.entered.set()
            assert cancel is not None
            assert cancel.wait(3)
            raise RequestCancelled
        if "block-until-release" in json.dumps(assignment):
            self.entered.set()
            assert self.release.wait(3)
        if "fail-this-turn" in json.dumps(assignment):
            message = "requested test failure"
            raise ValueError(message)
        if "no-answer-this-turn" in json.dumps(assignment):
            output = []
        elif input_items[-1].get("type") == "function_call_output":
            evidence = input_items[-1]["output"]
            text = f"Remembered {evidence}"
            yield {"type": "text", "text": text}
            yield {"type": "content_end"}
            output = [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                }
            ]
        else:
            output = [
                {
                    "type": "function_call",
                    "call_id": f"read-{len(self.inputs)}",
                    "name": "fs",
                    "arguments": json.dumps({
                        "ops": [
                            {
                                "key": f"read-{len(self.inputs)}",
                                "op": "read",
                                "path": "evidence.txt",
                            }
                        ],
                        "expect": {"expected_bytes": 10000},
                    }),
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


class ResumeSession:
    def __init__(self, directory, shutdown):
        self.directory = directory
        self.completed = queue.Queue()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.model = ResumeModel(self.entered, self.release)
        self.resources = ResumeResources(shutdown)
        self.background = BackgroundWork(
            directory,
            shutdown,
            shutdown_timeout_seconds=1,
            max_jobs=4,
            notify=self.completed.put,
        )
        self.ledger = UsageLedger(directory / "meta.jsonl", io.StringIO())
        self.tool = self.other_tool(
            "parent", directory_state=DirectoryState(directory)
        )
        self.tool.capture(
            self.model,
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "original-context"}
                    ],
                }
            ],
        )

    def other_tool(self, name, *, directory_state):
        return SubagentTool(
            self.resources,
            self.background,
            name,
            self.directory,
            _run_agent,
            self.ledger,
            directory_state=directory_state,
        )

    def launch(self, task="first", **arguments):
        result = execute_tool(self.tool, {"task": task, **arguments})
        assert not result.failed, result
        return result.details

    def finish(self, accepted):
        assert self.completed.get(timeout=4) == "parent"
        return json.loads(
            (self.directory / accepted["output_file"]).read_text()
        )


@pytest.fixture
def session(tmp_path):
    with Shutdown() as shutdown:
        session = ResumeSession(tmp_path, shutdown)
        try:
            yield session
        finally:
            session.release.set()
            session.tool.close()


@pytest.mark.parametrize("target", [None, "anthropic/other-model"])
def test_resume_preserves_child_history_tools_and_separate_results(
    session, target
):
    options = {} if target is None else {"model": target}
    first = session.launch(access="read_only", **options)
    original = session.finish(first)
    assert original["status"] == "success", original.get("error", original)
    assert first["turn"] == original["turn"] == 1
    assert first["agent_id"] == original["agent_id"]
    assert "tool-state=1" in original["result"]
    original_bytes = (session.directory / first["output_file"]).read_bytes()
    session.background.acknowledge("parent", [first["id"]])

    session.model.model = "changed-parent-model"
    session.tool.capture(
        session.model,
        [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": "unrelated-new-parent-context",
                    }
                ],
            }
        ],
    )
    second = session.launch("followup", agent_id=first["agent_id"])
    followup = session.finish(second)

    assert followup["status"] == "success", followup
    assert second["turn"] == followup["turn"] == 2
    assert second["agent_id"] == followup["agent_id"] == first["agent_id"]
    assert second["id"] != first["id"]
    assert second["output_file"] != first["output_file"]
    assert followup["directory"] == original["directory"]
    for field in ("provider", "model", "access"):
        assert followup[field] == original[field]
    assert "tool-state=2" in followup["result"]
    assert (
        session.directory / first["output_file"]
    ).read_bytes() == original_bytes
    assert len(list((session.directory / "agents").iterdir())) == 1
    store = HistoryStore(Path(original["directory"]) / "conversation.jsonl")
    try:
        history = ConversationHistory(store).items()
    finally:
        store.close()
    text = json.dumps(history)
    assert text.count("original-context") == 1
    assert "unrelated-new-parent-context" not in text
    assert "tool-state=1" in text
    assert "tool-state=2" in text
    assert "Assignment: followup" in text


def test_resume_missing_directory_reports_error_without_consuming_turn(session):
    worktree = session.directory / "worktree"
    worktree.mkdir()
    session.tool = session.other_tool(
        "parent", directory_state=DirectoryState(worktree)
    )
    session.tool.capture(session.model, [])
    first = session.launch(context="empty")
    assert session.finish(first)["status"] == "success"
    worktree.rmdir()

    rejected = execute_tool(
        session.tool, {"agent_id": first["agent_id"], "task": "next"}
    )
    assert rejected.failed, rejected
    assert str(worktree) in rejected.text

    # A rejected resume preserves the successful child and its turn number.
    worktree.mkdir()
    resumed = session.launch("next", agent_id=first["agent_id"])
    assert resumed["turn"] == 2
    assert session.finish(resumed)["status"] == "success"


@pytest.mark.parametrize("context", ["fork", "startup", "empty"])
def test_explicit_context_launches_with_selected_history(session, context):
    session.resources.set_startup_message(lambda: "startup-context-marker")
    first = session.launch(context=context)
    result = session.finish(first)
    assert result["status"] == "success"
    initial = json.dumps(session.model.children[0].inputs[0])
    assert ("original-context" in initial) == (context == "fork")
    assert ("startup-context-marker" in initial) == (context == "startup")


def test_unknown_subagent_fields_identify_rejected_and_accepted_fields(session):
    result = execute_tool(session.tool, {"task": "review", "typo": True})
    error = result.details["error"]
    assert "typo" in error
    assert "context" in error
    assert session.background.processes("parent")["jobs"] == []


@pytest.mark.parametrize("agent_id", [None, "", " ", 1, [], "unknown", "../x"])
def test_invalid_or_unknown_resume_never_launches_a_child(session, agent_id):
    result = execute_tool(
        session.tool, {"task": "followup", "agent_id": agent_id}
    )
    assert result.failed
    assert session.background.processes("parent")["jobs"] == []
    assert not (session.directory / "agents").exists()


@pytest.mark.parametrize(
    "override",
    [
        {"model": "parent-model"},
        {"model": "other"},
        {"access": "read_only"},
        {"access": "workspace"},
    ],
)
def test_resume_rejects_model_and_access_overrides(session, override):
    first = session.launch(access="read_only")
    assert session.finish(first)["status"] == "success"
    result = execute_tool(
        session.tool,
        {"task": "followup", "agent_id": first["agent_id"], **override},
    )
    assert result.failed
    second = session.launch("followup", agent_id=first["agent_id"])
    assert session.finish(second)["turn"] == 2


def test_other_owner_and_recreated_tool_cannot_resume_child(session):
    first = session.launch()
    assert session.finish(first)["status"] == "success"
    for name in ("different-parent", "parent"):
        other = session.other_tool(
            name, directory_state=DirectoryState(session.directory)
        )
        other.capture(session.model, [])
        result = execute_tool(
            other, {"task": "followup", "agent_id": first["agent_id"]}
        )
        assert result.failed
        other.close()


def test_running_followup_rejects_overlap_and_can_be_cancelled(session):
    first = session.launch()
    assert session.finish(first)["status"] == "success"
    second = session.launch("block-until-cancel", agent_id=first["agent_id"])
    assert session.entered.wait(2)
    rejected = execute_tool(
        session.tool, {"task": "overlap", "agent_id": first["agent_id"]}
    )
    assert rejected.failed
    assert session.background.kill("parent", second["id"])["killed"] == [
        second["id"]
    ]
    assert session.finish(second)["status"] == "interrupted"
    assert execute_tool(
        session.tool, {"task": "cannot-resume", "agent_id": first["agent_id"]}
    ).failed


def test_failed_followup_is_not_resumable_and_keeps_first_result(session):
    first = session.launch()
    original = session.finish(first)
    second = session.launch("fail-this-turn", agent_id=first["agent_id"])
    failed = session.finish(second)
    assert failed["status"] == "error", failed
    assert "requested test failure" in failed["error"]
    assert execute_tool(
        session.tool, {"task": "cannot-resume", "agent_id": first["agent_id"]}
    ).failed
    assert (
        json.loads((session.directory / first["output_file"]).read_text())
        == original
    )


def test_resume_limit_rejection_does_not_consume_turn(session):
    session.resources.settings["max_active"] = 1
    first = session.launch()
    assert session.finish(first)["status"] == "success"
    busy = session.launch("block-until-release")
    assert session.entered.wait(2)
    assert execute_tool(
        session.tool, {"task": "followup", "agent_id": first["agent_id"]}
    ).failed
    session.release.set()
    assert session.finish(busy)["status"] == "success"
    second = session.launch("followup", agent_id=first["agent_id"])
    assert session.finish(second)["turn"] == 2


def test_followup_without_answer_does_not_return_previous_answer(session):
    first = session.launch()
    assert session.finish(first)["status"] == "success"
    second = session.launch("no-answer-this-turn", agent_id=first["agent_id"])
    failed = session.finish(second)
    assert failed["status"] == "error", failed
    assert "without a final response" in failed["error"]


@pytest.mark.parametrize("ending", ["close", "fail-this-turn"])
def test_child_resources_survive_idle_and_release_at_end(session, ending):
    first = session.launch()
    assert session.finish(first)["status"] == "success"
    tools = session.resources.created[0]
    assert not tools.closed.is_set()
    if ending == "close":
        session.tool.close()
        assert execute_tool(session.tool, {"task": "new"}).failed
    else:
        second = session.launch(ending, agent_id=first["agent_id"])
        assert session.finish(second)["status"] == "error"
    assert tools.closed.wait(1)


def test_background_limit_rejection_preserves_followup_admission(session):
    # Different parent owners share the background limit, not active counts.
    first = session.launch()
    assert session.finish(first)["status"] == "success"
    session.background._max_jobs = 1
    other = session.other_tool(
        "other", directory_state=DirectoryState(session.directory)
    )
    other.capture(session.model, [])
    try:
        result = execute_tool(other, {"task": "block-until-release"})
        assert not result.failed
        assert session.entered.wait(2)
        rejected = execute_tool(
            session.tool, {"task": "followup", "agent_id": first["agent_id"]}
        )
        assert rejected.failed
        session.release.set()
        assert session.completed.get(timeout=4) == "other"
        second = session.launch("followup", agent_id=first["agent_id"])
        assert session.finish(second)["turn"] == 2
    finally:
        session.release.set()
        other.close()
