import io
import json
import threading

import pytest

from clive.constants import INSTRUCTION_STATE_FILENAME
from clive.instructions import InstructionResolver
from clive.providers.http import Cancellation
from clive.session.compaction import estimate_tokens
from clive.session.exchange import PreparedExchange
from clive.session.history import message_item
from clive.session.instructions import InstructionContext
from clive.session.loop import _instruction_report
from clive.session.loop import AiSession
from clive.worker_thread import Shutdown


class ControlledSummaryModel:
    context_window = 1048576
    output_token_limit = None

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.fail = False
        self.fail_after = None
        self._completed = 0

    def compaction_client(self):
        return self

    def close(self):
        pass

    def stream_response(self, input_items, cancel=None, *, instructions=None):
        del input_items, cancel, instructions
        self.started.set()
        if not self.release.wait(timeout=5):
            message = "summary was not released"
            raise TimeoutError(message)
        if self.fail or (
            self.fail_after is not None and self._completed >= self.fail_after
        ):
            message = "summary failed"
            raise RuntimeError(message)
        self._completed += 1
        yield from ()
        return {
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "Earlier work was summarized.",
                        }
                    ],
                }
            ]
        }


@pytest.fixture
def instruction_ai(session_owner, tmp_path, make_history):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    source = root / "AGENTS.md"
    source.write_text("Initial rule.\n", encoding="utf-8")
    snapshots = tmp_path / "instructions"
    context = InstructionContext(
        InstructionResolver(
            (),
            home=tmp_path / "home",
            config_home=tmp_path / "config",
            codex_home=tmp_path / "codex",
        ),
        root,
        snapshot_directory=snapshots,
    )
    history = make_history(tmp_path / "conversation.jsonl")
    history.append(message_item("user", "Earlier request."))
    history.append(message_item("assistant", "Earlier answer. " * 1000))
    history.append(message_item("user", "Current request."))
    model = ControlledSummaryModel()
    shutdown = Shutdown()
    ai = AiSession(
        "primary",
        model,
        history,
        primary=True,
        shutdown=shutdown,
        compaction_config={
            "target_tokens": 4096,
            "trigger_tokens": 2,
            "output_reserve_tokens": 0,
            "input_reserve_tokens": 0,
            # One old turn is compacted; the current turn remains verbatim.
            "max_chunk_tokens": 1,
        },
        compaction_shutdown_timeout=5,
        owner=session_owner,
    )
    ai.instruction_context = context
    transcript = io.BytesIO()
    try:
        yield ai, context, source, model, transcript, snapshots
    finally:
        model.release.set()
        ai.close()
        shutdown.close()


def saved_baseline(snapshots):
    return json.loads(
        (snapshots / INSTRUCTION_STATE_FILENAME).read_text(encoding="utf-8")
    )["baseline"]


def compact(ai, automatic):
    if not automatic:
        return ai.compact_now((), cancel=Cancellation())
    assert ai.record_exchange(
        PreparedExchange(ai.model_client, ai.history.items()), 2, ()
    )
    assert ai.compaction is not None
    work = ai.compaction._work
    assert work is not None and work.wait(timeout=5)
    return ai.install_compaction(Cancellation())


@pytest.mark.parametrize("automatic", [False, True])
def test_successful_compaction_reloads_sources_and_rebases_retained_updates(
    instruction_ai, automatic
):
    ai, context, source, _model, transcript, snapshots = instruction_ai
    initial = _instruction_report(context, transcript, ai.history)
    baseline = saved_baseline(snapshots)
    source.write_text("Current rule.\n", encoding="utf-8")
    assert _instruction_report(context, transcript, ai.history) == initial
    old_update = ai.history.items()[-1]
    assert baseline in old_update["content"][0]["text"]

    result = compact(ai, automatic)

    assert result is not None and "error" not in result
    assert ai.history.compaction_entries()[0].kind == "summary"
    assert old_update in ai.history.items()
    refreshed = _instruction_report(context, transcript, ai.history)
    current_baseline = saved_baseline(snapshots)
    assert refreshed != initial
    assert "Current rule." in refreshed
    assert "Initial rule." not in refreshed
    assert current_baseline != baseline
    assert current_baseline not in old_update["content"][0]["text"]
    # The source is already incorporated into the new prefix, not reappended.
    assert ai.history.items()[-1] == old_update
    source.write_text("Later rule.\n", encoding="utf-8")
    assert _instruction_report(context, transcript, ai.history) == refreshed
    new_update = ai.history.items()[-1]["content"][0]["text"]
    assert current_baseline in new_update
    assert "-Current rule." in new_update
    assert "+Later rule." in new_update


@pytest.mark.parametrize("automatic", [False, True])
def test_failed_compaction_preserves_prefix_and_delivers_pending_changes(
    instruction_ai, automatic
):
    ai, context, source, model, transcript, snapshots = instruction_ai
    initial = _instruction_report(context, transcript, ai.history)
    baseline = saved_baseline(snapshots)
    before = ai.history.items()
    source.write_text("Pending rule.\n", encoding="utf-8")
    model.fail = True

    result = compact(ai, automatic)

    assert result["error"] == "summary failed"
    assert ai.history.items() == before
    assert _instruction_report(context, transcript, ai.history) == initial
    assert saved_baseline(snapshots) == baseline
    update = ai.history.items()[-1]["content"][0]["text"]
    assert "-Initial rule." in update
    assert "+Pending rule." in update
    assert baseline in update


def test_source_changes_during_automatic_compaction_survive_installation(
    instruction_ai,
):
    ai, context, source, model, transcript, snapshots = instruction_ai
    initial = _instruction_report(context, transcript, ai.history)
    baseline = saved_baseline(snapshots)
    model.release.clear()
    assert ai.record_exchange(
        PreparedExchange(ai.model_client, ai.history.items()), 2, ()
    )
    assert model.started.wait(timeout=5)
    assert ai.install_compaction(Cancellation()) is None
    source.write_text("Changed while summarizing.\n", encoding="utf-8")
    assert _instruction_report(context, transcript, ai.history) == initial
    delivered_during_work = ai.history.items()[-1]
    # A second change is not delivered before installation; reload must read it.
    source.write_text("Latest rule at installation.\n", encoding="utf-8")
    model.release.set()
    assert ai.compaction is not None
    work = ai.compaction._work
    assert work is not None and work.wait(timeout=5)

    result = ai.install_compaction(Cancellation())

    assert result is not None and "error" not in result
    assert delivered_during_work in ai.history.items()
    refreshed = _instruction_report(context, transcript, ai.history)
    assert "Latest rule at installation." in refreshed
    assert "Changed while summarizing." not in refreshed
    assert saved_baseline(snapshots) != baseline
    assert context.guard().check((source.parent,)) is None
    assert context.update_message() is None


def test_partial_manual_compaction_rebases_installed_instruction_state(
    instruction_ai,
):
    ai, context, source, model, transcript, snapshots = instruction_ai
    initial = _instruction_report(context, transcript, ai.history)
    baseline = saved_baseline(snapshots)
    source.write_text("Current rule.\n", encoding="utf-8")
    assert _instruction_report(context, transcript, ai.history) == initial
    model.fail_after = 1
    ai.compaction._config["target_tokens"] = (
        estimate_tokens(ai._fixed_runtime(())) + 64
    )

    result = ai.compact_now((), cancel=Cancellation())

    assert result["error"] == "summary failed"
    assert result["after_tokens"] < result["before_tokens"]
    assert ai.history.compaction_entries()[0].kind == "summary"
    assert "Current rule." in _instruction_report(
        context, transcript, ai.history
    )
    assert saved_baseline(snapshots) != baseline
