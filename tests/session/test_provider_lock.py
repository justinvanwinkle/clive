import json
from types import SimpleNamespace

import pytest

from clive.app import _prepare_ai_registry
from clive.app import _restore_session
from clive.app import _run_configured
from clive.app import ModelTarget
from clive.app import SessionLease
from clive.input_history import InputHistory
from clive.session.conversation import ConversationHistory
from clive.session.history import message_item
from clive.session.history import save_restart_history
from clive.session.journal import HistoryStore
from clive.session.loop import AiSession
from clive.session.ownership import ResourceOwner
from tests.session.test_model_switch import Model


@pytest.fixture
def owner():
    owner = ResourceOwner()
    try:
        yield owner
    finally:
        owner.close()


def test_provider_change_rejected_without_touching_live_session(history, owner):
    original = Model("anthropic", "opus")
    history.append(message_item("user", "keep this"))
    history.append({"type": "reasoning", "encrypted_content": "keep opaque"})
    before = history.snapshot()
    ai = AiSession("primary", original, history, primary=True, owner=owner)
    with pytest.raises(ValueError, match="cannot switch provider"):
        ai.set_model("codex/astra")
    assert ai.model_client is original
    assert history.snapshot() == before
    assert not original.closed


@pytest.mark.parametrize("source", ["registry", "restart"])
def test_resume_provider_change_preserves_all_saved_history(tmp_path, source):
    (tmp_path / "conversation.jsonl").write_text("current conversation\n")
    (tmp_path / "conversation.codex.jsonl").write_text("older conversation\n")
    if source == "registry":
        (tmp_path / "ais.json").write_text(
            json.dumps([
                {"name": "primary", "provider": "codex", "primary": True}
            ])
        )
    else:
        save_restart_history(tmp_path, "codex", InputHistory(("old input",)))
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    inputs = InputHistory(("current input",))
    with pytest.raises(ValueError, match="cannot switch provider"):
        _restore_session("anthropic", tmp_path, inputs)
    assert {
        path.name: path.read_bytes() for path in tmp_path.iterdir()
    } == before
    assert inputs.values() == ("current input",)


def test_secondary_provider_change_rejected_before_registry_or_history_writes(
    tmp_path, owner
):
    original = {
        "name": "reviewer",
        "provider": "codex",
        "model": "old",
        "file": "conversation.reviewer.jsonl",
        "primary": False,
    }
    (tmp_path / "ais.json").write_text(json.dumps([original]))
    (tmp_path / original["file"]).write_text("review history\n")
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    definitions = [
        {**original, "name": "new", "file": "conversation.new.jsonl"},
        {**original, "provider": "anthropic"},
    ]
    with pytest.raises(ValueError, match="cannot switch provider"):
        _prepare_ai_registry(tmp_path, definitions, restarted=True, owner=owner)
    assert {
        path.name: path.read_bytes() for path in tmp_path.iterdir()
    } == before


def test_rejected_resume_releases_session_lock(tmp_path):
    save_restart_history(tmp_path, "codex", InputHistory(("saved",)))
    with pytest.raises(ValueError, match="cannot switch provider"):
        _run_configured(
            arguments=None,
            config=SimpleNamespace(provider="anthropic"),
            restoring=True,
            redraw_journal=False,
            restarted_session=tmp_path,
            inherited_lock=None,
            input_history=InputHistory(),
            shutdown=None,
            model_target=ModelTarget("anthropic", "opus"),
        )
    lease = SessionLease.try_acquire(tmp_path)
    assert lease is not None
    lease.close()


def test_same_provider_resume_restores_input_without_changing_conversation(
    tmp_path,
):
    conversation = tmp_path / "conversation.jsonl"
    conversation.write_text("original history\n")
    save_restart_history(tmp_path, "codex", InputHistory(("saved",)))
    inputs = InputHistory()
    _restore_session("codex", tmp_path, inputs)
    assert inputs.values() == ("saved",)
    assert conversation.read_text() == "original history\n"


def test_same_provider_secondary_model_change_preserves_history(
    tmp_path, owner
):
    original = {
        "name": "reviewer",
        "provider": "codex",
        "model": "old",
        "file": "conversation.reviewer.jsonl",
        "primary": False,
    }
    path = tmp_path / original["file"]
    history = ConversationHistory(HistoryStore(path))
    try:
        history.append(message_item("user", "retained evidence"))
        before = history.snapshot()
    finally:
        history.close()
    (tmp_path / "ais.json").write_text(json.dumps([original]))
    histories = _prepare_ai_registry(
        tmp_path, [{**original, "model": "next"}], restarted=True, owner=owner
    )
    assert histories["reviewer"].snapshot() == before
