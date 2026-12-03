import hashlib
import io
import json

import pytest

from clive.directories import DirectoryState
from clive.editing.undo import UndoManager
from clive.input_history import InputHistory
from clive.instructions import InstructionResolver
from clive.session.loop import AiSession
from clive.session.loop import run_session
from clive.session.loop import SessionTimeouts
from clive.tools.server import ToolClient
from tests.tool_server import make_builtin_server

CREATE_PACKAGE_FILE = """\
*** Begin Patch
*** Add File: pkg/made.txt
+made
*** End Patch"""


def model_reply(item):
    return {
        "output": [item],
        "usage": {
            "input_tokens": 1,
            "output_tokens": 1,
            "input_tokens_details": {
                "cached_tokens": 0,
                "cache_write_tokens": 0,
            },
        },
    }


def done_message():
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "done"}],
    }


@pytest.fixture
def instruction_session(
    session_owner, session_shutdown, tmp_path, make_history
):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    session = tmp_path / "session"
    session.mkdir()
    resolver = InstructionResolver(
        ("CLAUDE.md",),
        home=tmp_path / "home",
        config_home=tmp_path / "config",
        codex_home=tmp_path / "codex",
    )
    tools = ToolClient(
        make_builtin_server(root, UndoManager(session / "undo"), session)
    )
    history = make_history(session / "conversation.jsonl")

    def run(model, prompt, **options):
        ai = AiSession(
            "primary",
            model,
            history,
            primary=True,
            tool_client=tools,
            directory_state=DirectoryState(root),
            owner=session_owner,
        )
        run_session(
            io.StringIO(),
            io.BytesIO(),
            io.StringIO(),
            session,
            ai_sessions=[ai],
            quiet=True,
            color=False,
            max_shell_output_bytes=10000,
            max_background_jobs=1,
            timeouts=SessionTimeouts(),
            initial_prompt=prompt,
            instruction_resolver=resolver,
            git_root=root,
            output=io.StringIO(),
            show_process=False,
            **options,
            shutdown=session_shutdown,
            input_history=InputHistory(),
        )

    return root, history, run


class InstructionAwareModel:
    supports_cache_upgrade = False
    provider = "codex"
    model = "test"

    def __init__(self, root, *, track_instruction_prefix=False):
        self.auth = None
        self.root = root
        self.track_instruction_prefix = track_instruction_prefix
        self.requests = []
        self.delivered_instructions = []

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        del tools, cancel
        self.requests.append(json.loads(json.dumps(input_items)))
        if self.track_instruction_prefix:
            self.delivered_instructions.append(instructions)
        attempt = len(self.requests)
        request = json.dumps(input_items)
        if attempt == 1:
            if self.track_instruction_prefix:
                assert "Package-only rule" not in (instructions or "")
            assert "Package-only rule" not in request
        elif attempt == 2:
            if self.track_instruction_prefix:
                assert instructions == self.delivered_instructions[0]
            assert "Package-only rule" in request
            assert "not executed" in request
            assert not (self.root / "pkg" / "made.txt").exists()
        else:
            assert (self.root / "pkg" / "made.txt").read_text() == "made\n"
            yield {"type": "text", "text": "done"}
            yield {"type": "content_end"}
            return model_reply(done_message())
        return model_reply({
            "type": "function_call",
            "call_id": f"attempt-{attempt}",
            "name": "fs",
            "arguments": json.dumps({
                "key": "create",
                "ops": [
                    {
                        "key": "create-file",
                        "op": "patch",
                        "document": CREATE_PACKAGE_FILE,
                    }
                ],
                "expect": {"expected_bytes": 10000},
            }),
        })


@pytest.mark.parametrize(
    "track_instruction_prefix",
    [False, True],
    ids=["retry-with-reused-key", "preserve-instruction-prefix"],
)
def test_new_scope_reaches_model_before_patch_is_executed(
    instruction_session, track_instruction_prefix
):
    root, history, run = instruction_session
    (root / "pkg").mkdir()
    (root / "pkg" / "AGENTS.md").write_text("Package-only rule")
    model = InstructionAwareModel(
        root, track_instruction_prefix=track_instruction_prefix
    )
    run(model, "Create pkg/made.txt")
    assert len(model.requests) == 3
    assert (root / "pkg" / "made.txt").read_text() == "made\n"
    assert "Package-only rule" in json.dumps(history.items())
    assert model.requests[1][: len(model.requests[0])] == model.requests[0]
    if track_instruction_prefix:
        initial = model.delivered_instructions[0]
        assert model.delivered_instructions == [initial] * 3
        assert "Package-only rule" not in initial
        assert model.requests[1][-1]["role"] == "developer"
        assert "Package-only rule" in json.dumps(model.requests[1][-1])


class ChangingInstructionModel:
    supports_cache_upgrade = False
    provider = "codex"
    model = "test"

    def __init__(self, source):
        self.auth = None
        self.source = source
        self.requests = []
        self.instructions = []

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        del tools, cancel
        self.requests.append(json.loads(json.dumps(input_items)))
        self.instructions.append(instructions)
        if len(self.requests) == 1:
            self.source.write_text("Use the new policy.\n", encoding="utf-8")
        yield from ()
        attempt = len(self.requests)
        if attempt == 3:
            return model_reply(done_message())
        return model_reply({
            "type": "function_call",
            "call_id": f"read-{attempt}",
            "name": "fs",
            "arguments": json.dumps({
                "key": f"read-call-{attempt}",
                "ops": [
                    {
                        "key": f"read-file-{attempt}",
                        "op": "read",
                        "path": "target.txt",
                    }
                ],
                "expect": {"expected_bytes": 10000},
            }),
        })


@pytest.mark.parametrize("explicit", [False, True])
def test_modified_instructions_append_one_diff_and_preserve_prior_requests(
    instruction_session, explicit
):
    root, history, run = instruction_session
    (root / "target.txt").write_text("A target independent of the rules.\n")
    source = root / ("extra.md" if explicit else "AGENTS.md")
    source.write_text("Use the old policy.\n", encoding="utf-8")
    startup_files = ()
    if explicit:
        startup_files = (
            {
                "path": str(source),
                "instructions": False,
                "explicit": True,
                "digest": hashlib.sha256(source.read_bytes()).hexdigest()[:12],
                "model_report_instructions": "Use the old policy.\n",
            },
        )
    model = ChangingInstructionModel(source)
    run(model, "Read target.txt", startup_files=startup_files)
    assert len(model.requests) == 3
    assert "Use the old policy." in json.dumps([
        model.instructions[0],
        model.requests[0],
    ])
    assert model.instructions == [model.instructions[0]] * 3
    for previous, current in zip(
        model.requests, model.requests[1:], strict=False
    ):
        assert current[: len(previous)] == previous
    update = model.requests[1][-1]
    assert update["role"] == "developer"
    text = update["content"][0]["text"]
    assert "-Use the old policy." in text
    assert "+Use the new policy." in text
    assert str(source) in text
    assert model.requests[2].count(update) == 1
    assert history.items().count(update) == 1
