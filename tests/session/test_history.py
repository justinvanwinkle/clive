import io
import json

import pytest

from clive.input_history import InputHistory
from clive.session.conversation import ConversationHistory
from clive.session.history import ALREADY_STREAMED
from clive.session.history import append_interaction
from clive.session.history import append_prefix_fragment
from clive.session.history import restore_restart_history
from clive.session.history import save_restart_history
from clive.session.journal import HistoryStore


def test_input_history_has_one_explicit_independent_owner():
    first = InputHistory(("first",))
    second = InputHistory(("second",))

    first.add("more")

    assert first.values() == ("first", "more")
    assert second.values() == ("second",)


def test_prefix_fragment_appends_utf8_bytes():
    log = io.BytesIO()

    append_prefix_fragment(log, "caf\u00e9")

    assert log.getvalue() == "caf\u00e9\n".encode()


@pytest.mark.parametrize(
    ("item", "fragment", "expected_prefix"),
    [
        (
            {"role": "user", "content": []},
            "<user>hi</user>",
            b"<user>hi</user>\n",
        ),
        ({"type": "message", "content": []}, ALREADY_STREAMED, b""),
    ],
    ids=["new-fragment", "already-streamed"],
)
def test_interaction_records_item_without_repeating_streamed_fragment(
    tmp_path, item, fragment, expected_prefix
):
    history = ConversationHistory(HistoryStore(tmp_path / "conversation.jsonl"))
    prefix = io.BytesIO()

    append_interaction(history, prefix, item, fragment)

    assert history.items() == (item,)
    assert prefix.getvalue() == expected_prefix


def test_restart_provider_mismatch_keeps_saved_input_history(tmp_path):
    save_restart_history(tmp_path, "codex", InputHistory(("saved",)))
    path = tmp_path / ".restart-history.json"
    before = path.read_bytes()
    history = InputHistory(("current",))
    with pytest.raises(ValueError, match="cannot switch provider"):
        restore_restart_history(
            tmp_path, history, expected_provider="anthropic"
        )
    assert history.values() == ("current",)
    assert path.read_bytes() == before


def test_restart_history_replacement_preserves_previous_record(tmp_path):
    save_restart_history(tmp_path, "codex", InputHistory(("saved",)))
    path = tmp_path / ".restart-history.json"
    with path.open() as previous:
        save_restart_history(tmp_path, "codex", InputHistory(("new",)))
        assert json.load(previous)["history"] == ["saved"]
    assert json.loads(path.read_text())["history"] == ["new"]


def test_restart_history_round_trips_input_and_provider(tmp_path):
    input_history = InputHistory(("one", "two"))

    save_restart_history(tmp_path, "codex", input_history)
    restored_history = InputHistory()
    provider = restore_restart_history(tmp_path, restored_history)

    assert provider == "codex"
    assert restored_history.values() == ("one", "two")
    assert not (tmp_path / ".restart-history.json").exists()


def test_invalid_restart_history_fails_without_deleting_file(tmp_path):
    path = tmp_path / ".restart-history.json"
    path.write_text(json.dumps({"history": [1], "provider": "codex"}))

    with pytest.raises(ValueError, match="invalid restart input history"):
        restore_restart_history(tmp_path, InputHistory())

    assert path.exists()


def test_missing_restart_history_returns_none(tmp_path):
    assert restore_restart_history(tmp_path, InputHistory()) is None
