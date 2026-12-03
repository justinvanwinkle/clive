import io
import json
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from clive.directories import DirectoryState
from clive.providers.http import RequestCancelled
from clive.session.airc import AircChannel
from clive.session.background import BackgroundWork
from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.loop import _run_agent
from clive.session.subagents import AgentCancellation
from clive.session.subagents import SubagentTool
from clive.session.subagents import ToolRoundBudget
from clive.session.usage import UsageLedger
from clive.tools.result import ToolResult
from clive.worker_thread import Shutdown
from tests.session.test_subagents import AgentModel
from tests.session.test_subagents import Resources
from tests.session.test_subagents import Tools
from tests.tool_server import execute_tool


class InterruptControl:
    def __init__(self, mode):
        self.mode = mode
        self.events = queue.Queue()
        self.cancelled = threading.Event()
        self.release = threading.Event()
        self.finish_response = threading.Event()

    def block(self, cancel):
        self.events.put(("entered", cancel))
        assert cancel.wait(5)
        self.cancelled.set()
        if self.mode not in ("deadline", "setup-deadline"):
            assert self.release.wait(5)
        raise RequestCancelled


class InterruptModel(AgentModel):
    def __init__(self, control):
        super().__init__()
        self.control = control
        self.closed = threading.Event()

    def close(self):
        self.closed.set()

    def fork(self, *, model, reasoning_effort, prompt_cache_key=None):
        del prompt_cache_key
        child = InterruptModel(self.control)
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
        request = len(self.inputs)
        mode = self.control.mode
        if mode == "release":
            self.control.events.put(("entered", cancel))
            assert self.control.finish_response.wait(5)
        if mode == "deadline" or (mode == "http" and request == 1):
            self.control.block(cancel)
        if mode == "budget" and request == 2:
            self.control.block(cancel)
        if (mode in ("tools", "last-tool") and request == 1) or (
            mode == "budget" and request in (1, 3)
        ):
            keys = ("first", "must-not-run") if mode == "tools" else ("first",)
            output = [
                {
                    "type": "function_call",
                    "call_id": f"{key}-{request}",
                    "name": "fs",
                    "arguments": json.dumps({
                        "key": key,
                        "expect": {"expected_bytes": 10000},
                    }),
                }
                for key in keys
            ]
        else:
            text = "continued from channel evidence"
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


class EffectTools(Tools):
    def __init__(self, directory, control, owner):
        super().__init__()
        self._effects_directory = directory
        self.control = control
        self.closed = threading.Event()
        owner.add(self)

    def close(self):
        self.closed.set()

    def invoke(self, name, fields, inputs, cancel, output_path):
        key = inputs.key
        assert key is not None
        with (self._effects_directory / "effects.txt").open("a") as effects:
            effects.write(key + "\n")
        if self.control.mode in ("tools", "last-tool"):
            assert cancel is not None
            self.control.events.put(("entered", cancel))
            with cancel.blocking_on(ToolWait(self.control.cancelled)):
                assert self.control.cancelled.wait(5)
            assert self.control.release.wait(5)
            return ToolResult.from_details(
                {"status": "interrupted", "effect": key}, failed=True
            )
        return ToolResult.from_details({"status": "success", "effect": key})


class ToolWait:
    def __init__(self, cancelled):
        self.cancelled = cancelled

    def interrupt(self):
        self.cancelled.set()


class InterruptResources(Resources):
    def __init__(self, directory, shutdown, control):
        super().__init__(shutdown)
        self.directory = directory
        self.control = control

    def tools(self, model, directory, access, *, owner, cancel=None):
        del model, directory, access
        tools = EffectTools(self.directory, self.control, owner)
        with self._lock:
            self.created.append(tools)
        if self.control.mode in ("setup", "setup-deadline"):
            assert cancel is not None
            self.control.block(cancel)
        return tools


class InterruptSession:
    def __init__(self, directory, shutdown, *, mode="http"):
        self.directory = directory
        self.shutdown = shutdown
        self.control = InterruptControl(mode)
        self.channel = AircChannel(
            directory / "airc.jsonl", max_message_chars=10000, read_limit=10000
        )
        self.parent = self.channel.register("primary", kind="agent")
        self.model = InterruptModel(self.control)
        self.resources = InterruptResources(directory, shutdown, self.control)
        self.background = BackgroundWork(
            directory,
            shutdown,
            shutdown_timeout_seconds=1,
            max_jobs=4,
            notify=lambda owner: self.control.events.put(("completed", owner)),
        )
        self.tool = SubagentTool(
            self.resources,
            self.background,
            "primary",
            directory,
            _run_agent,
            UsageLedger(directory / "meta.jsonl", io.StringIO()),
            airc=self.channel,
            directory_state=DirectoryState(directory),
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

    def launch(self, **arguments):
        result = execute_tool(
            self.tool, {"task": "original-assignment", **arguments}
        )
        assert not result.failed, result
        return result.details

    def entered(self):
        kind, cancel = self.control.events.get(timeout=3)
        assert kind == "entered"
        return cancel

    def interrupt(self, accepted, reason="change direction"):
        return self.parent.post(f"/interrupt @{accepted['agent_id']} {reason}")

    def finish(self, accepted):
        kind, owner = self.control.events.get(timeout=3)
        assert (kind, owner) == ("completed", "primary")
        return self.result(accepted)

    def result(self, accepted):
        return json.loads(
            (self.directory / accepted["output_file"]).read_text()
        )

    def history(self, accepted):
        path = (
            self.directory
            / "agents"
            / accepted["agent_id"]
            / "conversation.jsonl"
        )
        history = ConversationHistory(HistoryStore(path))
        try:
            return history.items()
        finally:
            history.close()

    def close(self):
        self.control.release.set()
        self.control.finish_response.set()
        try:
            self.tool.close()
        finally:
            self.channel.close()


@pytest.fixture
def session(tmp_path):
    with Shutdown() as shutdown:
        session = InterruptSession(tmp_path, shutdown)
        try:
            yield session
        finally:
            session.close()


def test_http_interrupt_continues_same_job_and_preserves_context_once(session):
    accepted = session.launch()
    cancel = session.entered()
    ordinary = session.parent.post("ordinary channel discussion")
    mention = session.parent.post(f"@{accepted['agent_id']} status please")
    assert not cancel.is_cancelled
    command = session.interrupt(accepted)
    assert session.control.cancelled.wait(1)
    assert (
        session.background.processes("primary")["jobs"][0]["id"]
        == (accepted["id"])
    )
    session.control.release.set()
    result = session.finish(accepted)

    assert result["status"] == "success", result
    assert result["turn"] == accepted["turn"] == 1
    assert result["agent_id"] == accepted["agent_id"]
    assert len(session.model.children) == 1
    child = session.model.children[0]
    assert len(child.inputs) == 2
    text = json.dumps(session.history(accepted))
    assert text.count("original-context") == 1
    assert text.count("Assignment: original-assignment") == 1
    assert mention["text"] in text
    assert command["text"] in text
    assert ordinary["text"] not in text
    assert any(
        row["sender"] == accepted["agent_id"]
        and "previous work stopped" in row["text"]
        for row in session.channel.read()["messages"]
    )
    assert not session.resources.created[0].closed.is_set()
    session.tool.close()
    assert session.resources.created[0].closed.is_set()
    assert session.channel.read()["participants"] == [
        {"name": "primary", "kind": "agent"}
    ]


def test_interrupts_during_unwind_coalesce_without_overlapping_turns(session):
    accepted = session.launch()
    session.entered()
    messages = [session.interrupt(accepted, "first")]
    assert session.control.cancelled.wait(1)
    messages.extend([
        session.interrupt(accepted, "second"),
        session.interrupt(accepted, "third"),
    ])
    assert len(session.model.children[0].inputs) == 1
    session.control.release.set()
    assert session.finish(accepted)["status"] == "success"
    child = session.model.children[0]
    assert len(child.inputs) == 2
    for message in messages:
        assert message["text"] in json.dumps(child.inputs[-1])


@pytest.mark.parametrize("ending", ["kill", "shutdown"])
def test_terminal_cancellation_during_unwind_prevents_restart(session, ending):
    accepted = session.launch()
    session.entered()
    session.interrupt(accepted)
    assert session.control.cancelled.wait(1)
    if ending == "kill":
        session.background.kill("primary", accepted["id"])
    else:
        session.shutdown.begin()
    session.control.release.set()
    result = session.finish(accepted)
    assert result["status"] == "interrupted", result
    assert len(session.model.children[0].inputs) == 1
    assert session.resources.created[0].closed.is_set()


def test_idle_interrupt_waits_for_explicit_resume(session):
    session.control.mode = "finish"
    first = session.launch()
    assert session.finish(first)["status"] == "success"
    message = session.interrupt(first, "idle followup")
    assert not session.background.has_pending()
    assert len(session.model.children[0].inputs) == 1
    second = session.launch(agent_id=first["agent_id"])
    assert session.finish(second)["status"] == "success"
    assert second["turn"] == 2
    assert message["text"] in json.dumps(session.model.children[0].inputs[-1])


@pytest.mark.parametrize(
    "text",
    [
        'quoted "/interrupt @{agent} ignored"',
        "prefix /interrupt @{agent} ignored",
        "/interrupt @{agent}suffix ignored",
        "/interrupt @{agent}",
    ],
)
def test_noncommand_or_invalid_interrupt_does_not_cancel(session, text):
    accepted = session.launch()
    cancel = session.entered()
    message = session.parent.post(text.format(agent=accepted["agent_id"]))
    assert not cancel.is_cancelled
    if message["text"] == f"/interrupt @{accepted['agent_id']}":
        assert any(
            "Invalid interrupt" in row["text"]
            for row in session.channel.read()["messages"]
        )
    session.interrupt(accepted)
    session.control.release.set()
    assert session.finish(accepted)["status"] == "success"


@pytest.mark.parametrize("mode", ["tools", "last-tool"])
def test_interrupted_tool_records_effect_and_skips_remaining_calls(
    session, mode
):
    session.control.mode = mode
    accepted = session.launch()
    session.entered()
    session.interrupt(accepted)
    assert session.control.cancelled.wait(1)
    session.control.release.set()
    result = session.finish(accepted)
    assert result["status"] == "success", result
    assert (session.directory / "effects.txt").read_text() == "first\n"
    outputs = {
        item["call_id"]: json.loads(item["output"])
        for item in session.history(accepted)
        if item.get("type") == "function_call_output"
    }
    assert outputs["first-1"]["effect"] == "first"
    if mode == "tools":
        assert "error" in outputs["must-not-run-1"]
    else:
        assert set(outputs) == {"first-1"}


def test_interrupt_does_not_reset_tool_round_budget(session):
    session.control.mode = "budget"
    session.resources.settings["max_tool_rounds"] = 1
    accepted = session.launch()
    session.entered()
    session.interrupt(accepted)
    session.control.release.set()
    result = session.finish(accepted)
    assert result["status"] == "error", result
    assert "tool round limit" in result["error"]
    assert (session.directory / "effects.txt").read_text() == "first\n"


@pytest.mark.parametrize("mode", ["deadline", "setup-deadline"])
def test_repeated_interrupts_keep_original_deadline(session, mode):
    session.control.mode = mode
    session.resources.settings["timeout_seconds"] = 0.2
    accepted = session.launch()
    safety_deadline = time.monotonic() + 3
    attempts = 0
    while time.monotonic() < safety_deadline:
        kind, _value = session.control.events.get(timeout=3)
        if kind == "completed":
            break
        assert kind == "entered"
        attempts += 1
        session.interrupt(accepted)
    else:
        pytest.fail("interrupts extended the assignment deadline")
    assert attempts >= 2
    assert session.result(accepted)["status"] == "interrupted"
    if mode == "setup-deadline":
        assert all(child.closed.is_set() for child in session.model.children)
        assert all(tools.closed.is_set() for tools in session.resources.created)


def test_cancelled_assignment_immediately_cancels_new_attempt():
    assignment = AgentCancellation()
    assignment.cancel()
    attempt = AgentCancellation()
    with assignment.blocking_on(attempt):
        assert attempt.is_cancelled
        assert attempt.http.is_cancelled
        assert attempt.shell.is_cancelled


def test_tool_round_budget_tracks_limit_and_unlimited_mode():
    bounded = ToolRoundBudget(1)
    assert bounded.advance() is False
    assert bounded.advance() is True
    assert bounded.rounds == 2
    unlimited = ToolRoundBudget(0)
    assert unlimited.advance() is False
    assert unlimited.advance() is False


def test_setup_interrupt_retries_and_closes_only_incomplete_resources(session):
    session.control.mode = "setup"
    accepted = session.launch()
    session.entered()
    message = session.interrupt(accepted)
    assert session.control.cancelled.wait(1)
    session.control.mode = "finish"
    session.control.release.set()
    result = session.finish(accepted)
    assert result["status"] == "success", result
    failed, retained = session.model.children
    assert failed.inputs == []
    assert failed.closed.is_set()
    assert not retained.closed.is_set()
    assert session.resources.created[0].closed.is_set()
    assert not session.resources.created[1].closed.is_set()
    assert message["text"] in json.dumps(retained.inputs[0])
    text = json.dumps(session.history(accepted))
    assert text.count("original-context") == 1
    assert text.count("Assignment: original-assignment") == 1
    session.tool.close()
    assert retained.closed.is_set()
    assert session.resources.created[1].closed.is_set()


def test_terminal_cancel_during_setup_unwind_prevents_retry(session):
    session.control.mode = "setup"
    accepted = session.launch()
    session.entered()
    session.interrupt(accepted)
    assert session.control.cancelled.wait(1)
    session.background.kill("primary", accepted["id"])
    session.control.release.set()
    assert session.finish(accepted)["status"] == "interrupted"
    assert len(session.model.children) == 1
    assert session.model.children[0].closed.is_set()
    assert session.resources.created[0].closed.is_set()


class DelayedObserver:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def receive(self, message):
        if message["text"].endswith("delayed-command"):
            self.entered.set()
            assert self.release.wait(5)


def test_delayed_interrupt_cannot_cancel_retried_setup_before_delivery(session):
    observer = DelayedObserver()
    session.channel.register(
        "observer", kind="agent", on_message=observer.receive
    )
    session.control.mode = "setup"
    accepted = session.launch()
    session.entered()
    with ThreadPoolExecutor(max_workers=1) as pool:
        posted = pool.submit(session.interrupt, accepted, "delayed-command")
        try:
            assert observer.entered.wait(1)
            session.interrupt(accepted, "retry-setup")
            assert session.control.cancelled.wait(1)
            session.control.release.set()
            cancel = session.entered()
            observer.release.set()
            message = posted.result(timeout=1)
            assert not cancel.is_cancelled
            assert all(child.inputs == [] for child in session.model.children)
            session.control.mode = "finish"
            session.interrupt(accepted, "finish-setup")
            assert session.finish(accepted)["status"] == "success"
            retained = session.model.children[-1]
            assert message["text"] in json.dumps(retained.inputs[0])
            assert len(session.resources.created) == 3
            assert all(
                tools.closed.is_set() for tools in session.resources.created[:2]
            )
        finally:
            observer.release.set()
            session.control.release.set()


@pytest.mark.parametrize("boundary", ["resume", "interrupt"])
def test_delayed_interrupt_cannot_cancel_replacement_attempt(session, boundary):
    observer = DelayedObserver()
    session.channel.register(
        "observer", kind="agent", on_message=observer.receive
    )
    session.control.mode = "release" if boundary == "resume" else "http"
    first = session.launch()
    session.entered()
    with ThreadPoolExecutor(max_workers=1) as pool:
        posted = pool.submit(session.interrupt, first, "delayed-command")
        try:
            assert observer.entered.wait(1)
            if boundary == "resume":
                session.control.finish_response.set()
                assert session.finish(first)["status"] == "success"
                session.control.finish_response.clear()
                accepted = session.launch(agent_id=first["agent_id"])
            else:
                session.interrupt(first, "immediate-command")
                assert session.control.cancelled.wait(1)
                session.control.mode = "release"
                session.control.release.set()
                accepted = first
            cancel = session.entered()
            observer.release.set()
            message = posted.result(timeout=1)
            assert not cancel.is_cancelled
            assert message["text"] in json.dumps(
                session.model.children[0].inputs[-1]
            )
            session.control.finish_response.set()
            assert session.finish(accepted)["status"] == "success"
            assert len(session.model.children[0].inputs) == 2
        finally:
            observer.release.set()
            session.control.release.set()
            session.control.finish_response.set()
