import io
import json

import pytest

from clive.session.history import ALREADY_STREAMED
from clive.session.history import append_interaction
from clive.session.history import append_prefix_fragment
from clive.session.history import history_values
from clive.session.history import load_conversation
from clive.session.history import restore_history
from clive.session.history import restore_restart_history
from clive.session.history import retire_conversation
from clive.session.history import roll_conversation
from clive.session.history import save_restart_history
from clive.session.history import write_jsonl


@pytest.fixture(autouse=True)
def clear_history():
    restore_history(())
    yield
    restore_history(())


def test_prefix_fragment_appends_utf8_bytes():
    log = io.BytesIO()

    append_prefix_fragment(log, "caf\u00e9")

    assert log.getvalue() == "caf\u00e9\n".encode()


def test_interaction_records_item_and_fragment_together():
    log = io.StringIO()
    prefix = io.BytesIO()
    conversation = []
    item = {"role": "user", "content": []}

    append_interaction(log, conversation, prefix, item, "<user>hi</user>")

    assert conversation == [item]
    assert json.loads(log.getvalue()) == item
    assert prefix.getvalue() == b"<user>hi</user>\n"


def test_streamed_item_is_recorded_without_repeating_its_fragment():
    """Response text already reached prefix.log delta by delta."""
    log = io.StringIO()
    prefix = io.BytesIO()
    conversation = []
    item = {"type": "message", "content": []}

    append_interaction(log, conversation, prefix, item, ALREADY_STREAMED)

    assert conversation == [item]
    assert json.loads(log.getvalue()) == item
    assert prefix.getvalue() == b""


def test_load_conversation_restores_logged_items(tmp_path):
    path = tmp_path / "conversation.jsonl"
    items = [{"role": "user"}, {"role": "assistant"}]
    path.write_text("".join(f"{json.dumps(item)}\n" for item in items))

    assert load_conversation(path) == items


def test_retire_conversation_names_provider(tmp_path):
    conversation = tmp_path / "conversation.jsonl"
    conversation.write_text("record\n")

    retire_conversation(tmp_path, "codex")

    assert not conversation.exists()
    assert (tmp_path / "conversation.codex.jsonl").read_text() == "record\n"


def test_roll_conversation_archives_and_replaces_active_context(tmp_path):
    path = tmp_path / "conversation.jsonl"
    path.write_text('{"old":1}\n')
    replacement = [{"summary": 1}, {"recent": 2}]

    with path.open("a+", encoding="utf-8") as log:
        archive = roll_conversation(log, replacement)
        write_jsonl(log, {"after": 3})

    assert archive == str(tmp_path / "conversation.0001.jsonl")
    assert (tmp_path / "conversation.0001.jsonl").read_text() == (
        '{"old":1}\n'
    )
    assert load_conversation(path) == [*replacement, {"after": 3}]


def test_restart_history_round_trips_input_and_provider(tmp_path):
    restore_history(("one", "two"))

    save_restart_history(tmp_path, "codex")
    restore_history(())
    provider = restore_restart_history(tmp_path)

    assert provider == "codex"
    assert history_values() == ("one", "two")
    assert not (tmp_path / ".restart-history.json").exists()


def test_invalid_restart_history_fails_without_deleting_file(tmp_path):
    path = tmp_path / ".restart-history.json"
    path.write_text(json.dumps({"history": [1], "provider": "codex"}))

    with pytest.raises(ValueError, match="invalid restart input history"):
        restore_restart_history(tmp_path)

    assert path.exists()


def test_missing_restart_history_returns_none(tmp_path):
    assert restore_restart_history(tmp_path) is None
