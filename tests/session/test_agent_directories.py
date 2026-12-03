import io
import json
import threading
from contextlib import closing
from contextlib import redirect_stdout

import pytest

from clive.directories import directory_tools
from clive.directories import DirectoryState
from clive.directory_leases import directory_in_use
from clive.directory_leases import DirectoryLease
from clive.editing.undo import UndoManager
from clive.input_history import InputHistory
from clive.instructions import InstructionResolver
from clive.providers.http import Cancellation
from clive.session.background import BackgroundWork
from clive.session.conversation import ConversationHistory
from clive.session.instructions import InstructionContext
from clive.session.journal import HistoryStore
from clive.session.loop import AiSession
from clive.session.loop import run_session
from clive.session.loop import SessionTimeouts
from clive.session.ownership import ResourceOwner
from clive.session.subagents import ForkClient
from clive.session.subagents import SubagentTool
from clive.tools.arguments import split_tool_input
from clive.tools.result import ToolResult
from clive.tools.server import RipgrepTool
from clive.tools.server import ToolClient
from clive.worker_thread import Shutdown
from tests.session.test_loop import FakeModel
from tests.session.test_loop import TEST_USAGE
from tests.tool_server import execute_tool
from tests.tool_server import make_builtin_server


def test_initial_directory_state_survives_different_restart_directory(tmp_path):
    initial = tmp_path / "initial"
    other = tmp_path / "other"
    initial.mkdir()
    other.mkdir()
    saved = tmp_path / "directories.json"
    original = DirectoryState(initial, path=saved)
    assert saved.is_file()
    restored = DirectoryState(other, path=saved)
    assert restored.snapshot() == original.snapshot()
    assert restored.resolve() == initial


def test_relative_override_uses_stack_without_mutating_it(tmp_path):
    nested = tmp_path / "project" / "nested"
    nested.mkdir(parents=True)
    state = DirectoryState(tmp_path)
    state.push("project")
    before = state.snapshot()
    assert state.resolve("nested") == nested
    assert state.snapshot() == before
    assert state.pop()["cwd"] == str(tmp_path)


@pytest.mark.parametrize("shared_history", [True, False])
def test_child_stack_is_independent_and_persists_its_initial_base(
    tmp_path, shared_history
):
    project = tmp_path / "project"
    nested = project / "nested"
    nested.mkdir(parents=True)
    parent = DirectoryState(tmp_path)
    parent.push(str(project))
    saved = tmp_path / "child-directories.json"
    child = parent.fork(shared_history, path=saved)
    assert child.resolve() == project
    assert child.snapshot()["stack"] == (
        [str(project)] if shared_history else []
    )
    child.push("nested")
    assert parent.resolve() == project
    parent.pop()
    assert child.resolve() == nested
    restored = DirectoryState(tmp_path, path=saved)
    assert restored.snapshot() == child.snapshot()


def test_deleted_stack_top_can_be_inspected_and_popped_after_restart(tmp_path):
    removed = tmp_path / "removed"
    removed.mkdir()
    saved = tmp_path / "directories.json"
    state = DirectoryState(tmp_path, path=saved)
    state.push(str(removed))
    removed.rmdir()
    restored = DirectoryState(tmp_path, path=saved)
    assert restored.resolve() == removed
    tools = {tool.name: tool for tool in directory_tools(restored)}
    inspected = tools["pwd"].execute(Cancellation())
    assert inspected.details["cwd"] == str(removed)
    assert not tools["popd"].execute(Cancellation()).failed
    assert restored.resolve() == tmp_path


@pytest.mark.parametrize("value", [None, "", " ", 42])
def test_missing_or_invalid_push_path_does_not_modify_saved_state(
    tmp_path, value
):
    saved = tmp_path / "directories.json"
    state = DirectoryState(tmp_path, path=saved)
    before = saved.read_bytes()
    with pytest.raises(ValueError, match="pushd requires"):
        state.push(value)
    assert saved.read_bytes() == before


class DirectoryScriptModel(FakeModel):
    def __init__(self, calls):
        super().__init__()
        self._calls = iter(calls)
        self.instructions = []

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        del tools, cancel
        self.inputs.append(json.loads(json.dumps(input_items)))
        self.instructions.append(instructions)
        yield from ()
        call = next(self._calls, None)
        if call is None:
            return {"output": [], "usage": TEST_USAGE}
        name, arguments = call
        return {
            "output": [
                {
                    "type": "function_call",
                    "call_id": f"call-{len(self.inputs)}",
                    "name": name,
                    "arguments": json.dumps({
                        "key": f"operation-{len(self.inputs)}",
                        "expect": {"expected_bytes": 10000},
                        **arguments,
                    }),
                }
            ],
            "usage": TEST_USAGE,
        }


class ByteChannelOutput(io.StringIO):
    def __init__(self):
        super().__init__()
        self._binary = io.BytesIO()

    @property
    def buffer(self):
        return self._binary

    def rendered(self):
        return self.getvalue() + self._binary.getvalue().decode("utf-8")


def execute_scenario(tmp_path, state, model, *, commands=("do work", "/exit")):
    with closing(ResourceOwner()) as session_owner:
        inputs = iter(commands)
        input_options = (
            {"initial_prompt": "do work"}
            if commands == ("do work", "/exit")
            else {"read_line": lambda _prompt: next(inputs)}
        )
        output = ByteChannelOutput()
        session = tmp_path / "session"
        session.mkdir(exist_ok=True)
        history = ConversationHistory(
            HistoryStore(session / "conversation.jsonl")
        )
        client = ToolClient(
            make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
        )
        ai = AiSession(
            "primary",
            model,
            history,
            primary=True,
            directory_state=state,
            tool_client=client,
            owner=session_owner,
        )
        with (
            Shutdown() as shutdown,
            (session / "prefix.log").open("w+b") as prefix,
        ):
            with redirect_stdout(output):
                run_session(
                    io.StringIO(),
                    prefix,
                    io.StringIO(),
                    session,
                    quiet=True,
                    color=False,
                    ai_sessions=[ai],
                    max_shell_output_bytes=10000,
                    max_background_jobs=4,
                    **input_options,
                    shutdown=shutdown,
                    timeouts=SessionTimeouts(thread_shutdown_seconds=1),
                    input_history=InputHistory(),
                )
        return (history.items(), output.rendered())


def test_session_pushd_affects_real_file_tool_and_each_request_context(
    tmp_path,
):
    project = tmp_path / "project"
    project.mkdir()
    state = DirectoryState(tmp_path)
    model = DirectoryScriptModel([
        ("pushd", {"path": "project"}),
        (
            "fs",
            {
                "ops": [
                    {
                        "key": "create-file",
                        "op": "patch",
                        "document": (
                            "*** Begin Patch\n*** Add File: made.txt\n"
                            "+inside\n*** End Patch"
                        ),
                    }
                ]
            },
        ),
        ("pwd", {}),
        ("popd", {}),
    ])
    items, output = execute_scenario(tmp_path, state, model)
    assert "turn failed" not in output, output
    assert (project / "made.txt").exists(), (output, model.instructions, items)
    assert (project / "made.txt").read_text() == "inside\n"
    assert not (tmp_path / "made.txt").exists()
    assert state.resolve() == tmp_path
    assert str(project) in model.instructions[1]
    assert json.dumps(state.snapshot()) in model.instructions[-1]
    assert not any(
        item.get("role") == "developer"
        and "Current agent directory context" in str(item)
        for item in items
    )
    assert "turn failed" not in output


def test_interactive_directory_commands_do_not_require_model_calls(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    state = DirectoryState(tmp_path)
    model = DirectoryScriptModel([])
    _items, output = execute_scenario(
        tmp_path,
        state,
        model,
        commands=("/pushd project", "/pwd", "/popd", "/exit"),
    )
    assert state.resolve() == tmp_path
    assert str(project) in output
    assert model.inputs == []


def test_pwd_displays_directory_stack_without_json(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    state = DirectoryState(tmp_path)
    _items, output = execute_scenario(
        tmp_path,
        state,
        DirectoryScriptModel([]),
        commands=("/pushd project", "/pwd", "/exit"),
    )

    assert "Directory stack:" in output
    assert str(project) in output
    assert json.dumps([str(project)]) not in output


def test_interactive_shell_uses_the_agent_directory(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    state = DirectoryState(tmp_path)
    state.push(str(project))
    _items, output = execute_scenario(
        tmp_path, state, DirectoryScriptModel([]), commands=("!pwd", "/exit")
    )
    assert str(project) in output
    assert "operation failed" not in output


class PlainWrappedModel:
    provider = "codex"
    model = "model"
    auth = None
    supports_tools = True
    supports_ephemeral_tail = False
    reasoning_effort = None

    def __init__(self):
        self.inputs = []
        self.instructions = None

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        del tools, cancel
        self.inputs = input_items
        self.instructions = instructions
        yield from ()
        return {"output": []}

    def fork(self, **_options):
        return self


class NoSeed:
    def seed(self, *_arguments, **_options):
        return None


def test_fork_wrapper_delivers_instructions_to_plain_model_without_keyword():
    model = PlainWrappedModel()
    wrapped = ForkClient(model, NoSeed(), "model", 1)
    original = [{"role": "user", "content": "assignment"}]
    assert not list(
        wrapped.stream_response(
            original,
            cancel=Cancellation(),
            instructions="directory-context-signature",
        )
    )
    assert model.instructions == "directory-context-signature"
    assert model.inputs == original


class LocalDirectoryTool:
    def from_dict(self, fields, inputs):
        return LocalDirectoryTool()

    def instruction_directories(self):
        return ()


class RemoteDirectoryTool(LocalDirectoryTool):
    def instruction_directories(self):
        return None


@pytest.mark.parametrize("tool", [RipgrepTool(None), LocalDirectoryTool()])
def test_call_local_directory_instructions_are_delivered_before_execution(
    tmp_path, tool
):
    first = tmp_path / "first"
    second = tmp_path / "second"
    for root in (first, second):
        (root / ".git").mkdir(parents=True)
    (first / "AGENTS.md").write_text("first-scope-signature")
    (second / "AGENTS.md").write_text("second-scope-signature")
    resolver = InstructionResolver(
        ("AGENTS.md",),
        home=tmp_path / "home",
        config_home=tmp_path / "config",
        codex_home=tmp_path / "codex",
    )
    context = InstructionContext(resolver, first)
    assert "second-scope-signature" not in context.message()
    fields, inputs = split_tool_input(first, cwd=str(second), pattern="value")
    operation = tool.from_dict(fields, inputs)
    withheld = context.before_tool(inputs.cwd, operation)
    assert withheld.details["status"] == "instructions_changed"
    assert "second-scope-signature" in context.update_message()
    assert context.before_tool(inputs.cwd, operation) is None
    assert (
        context.before_tool("/remote-only-directory", RemoteDirectoryTool())
        is None
    )


@pytest.mark.parametrize("failed", [False, True])
def test_background_completion_releases_directory_even_when_work_fails(
    tmp_path, failed
):
    session = tmp_path / "session"
    session.mkdir()
    completed = threading.Event()
    lease = DirectoryLease(session, tmp_path)

    def work(_cancel, _output_path):
        if failed:
            message = "failed before using the directory"
            raise RuntimeError(message)
        return ToolResult("completed"), "success", 0

    with Shutdown() as shutdown:
        background = BackgroundWork(
            session,
            shutdown,
            shutdown_timeout_seconds=1,
            max_jobs=1,
            notify=lambda _name: completed.set(),
        )
        background.start(
            "primary",
            "work",
            work,
            on_complete=lease.close,
            cancellation=Cancellation(),
        )
        assert completed.wait(2)
        assert not directory_in_use(session, tmp_path)


class ObservedChildAdmission:
    def __init__(self, session, target, background):
        self.session = session
        self.target = target
        self.background = background
        self.saw_lease = False

    def start(self, *arguments, **options):
        self.saw_lease = directory_in_use(self.session, self.target)
        return self.background.start(*arguments, **options)


class MinimalChildResources:
    providers = frozenset({"codex"})

    def __init__(self):
        self.settings = {"max_active": 1, "seed_poll_seconds": 0.01}


def test_child_directory_is_leased_before_admission_and_released_on_failure(
    tmp_path,
):
    session = tmp_path / "session"
    session.mkdir()
    parent = DirectoryState(tmp_path)
    with Shutdown() as shutdown:
        background = BackgroundWork(
            session, shutdown, shutdown_timeout_seconds=1, max_jobs=0
        )
        admission = ObservedChildAdmission(session, tmp_path, background)
        tool = SubagentTool(
            MinimalChildResources(),
            admission,
            "primary",
            session,
            None,
            None,
            directory_state=parent,
        )
        tool.capture(PlainWrappedModel(), [])
        result = execute_tool(tool, {"task": "assignment", "context": "empty"})
    assert result.failed
    assert admission.saw_lease
    assert not directory_in_use(session, tmp_path)
