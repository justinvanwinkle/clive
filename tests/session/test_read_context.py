import hashlib
import io

import pytest

from clive.read_context import ReadBaseline
from clive.read_context import ReadContext
from clive.session.conversation import ConversationHistory
from clive.session.journal import carried_row
from clive.session.journal import HistoryStore
from clive.session.journal import item_row
from clive.session.tool_retention import record_retention
from clive.session.tool_retention import RetentionTool
from tests.tool_server import execute_tool


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def output(call_id, text):
    return {"type": "function_call_output", "call_id": call_id, "output": text}


def baseline(text, *, before=None, view="text"):
    return {
        "path": "/workspace/file.py",
        "view": view,
        "content": text,
        "digest": digest(text),
        "before_digest": None if before is None else digest(before),
    }


def test_read_context_replays_dependencies_and_stages_only_new_updates():
    context = ReadContext((
        [baseline("before")],
        [baseline("after", before="before")],
    ))
    assert context.lookup("/workspace/file.py", "text") == ReadBaseline(
        "after", digest("after")
    )
    assert context.updates == ()
    context.record(
        "/workspace/file.py", "text", "next", digest("next"), digest("after")
    )
    assert context.updates == (baseline("next", before="after"),)
    assert context.lookup("/workspace/file.py", "text").content == "next"


def test_missing_diff_dependency_does_not_invent_a_baseline():
    context = ReadContext(([baseline("after", before="before")],))
    assert context.lookup("/workspace/file.py", "text") is None
    assert context.updates == ()


def test_full_read_restores_a_missing_chain():
    context = ReadContext((
        [baseline("after", before="before")],
        [baseline("fresh")],
        [baseline("final", before="fresh")],
    ))
    assert context.lookup("/workspace/file.py", "text").content == "final"


def test_terminal_views_have_independent_baselines():
    context = ReadContext((
        [
            baseline("plain", view="terminal_plain"),
            baseline("raw", view="terminal_raw"),
        ],
    ))
    assert (
        context.lookup("/workspace/file.py", "terminal_plain").content
        == "plain"
    )
    assert context.lookup("/workspace/file.py", "terminal_raw").content == "raw"
    assert context.lookup("/workspace/file.py", "text") is None


def test_reload_reconstructs_the_same_baseline(tmp_path):
    path = tmp_path / "conversation.jsonl"
    history = ConversationHistory(HistoryStore(path))
    item = output("full", "before")
    history.append(item, read_baselines=[baseline("before")])
    history.append(
        output("diff", "diff"),
        read_baselines=[baseline("after", before="before")],
    )
    expected = history.read_context().lookup("/workspace/file.py", "text")
    assert history.items()[0] == item
    assert "read_baselines" not in history.snapshot()[0][0]
    history.close()
    restored = ConversationHistory(HistoryStore(path))
    try:
        assert (
            restored.read_context().lookup("/workspace/file.py", "text")
            == expected
        )
        assert expected.content == "after"
    finally:
        restored.close()


def test_compaction_drops_baseline_but_keeps_dependent_diff(tmp_path):
    history = ConversationHistory(HistoryStore(tmp_path / "conversation.jsonl"))
    try:
        history.append(
            output("full", "before"), read_baselines=[baseline("before")]
        )
        changed = output("diff", "diff")
        changed_id = history.append(
            changed, read_baselines=[baseline("after", before="before")]
        )
        _, _, through = history.snapshot()
        history.rewrite(
            [
                item_row({"role": "developer", "content": "summary"}),
                carried_row(changed_id, changed),
            ],
            through,
        )
        assert (
            history.read_context().lookup("/workspace/file.py", "text") is None
        )
    finally:
        history.close()


def test_compaction_preserves_metadata_for_unchanged_carried_items(tmp_path):
    path = tmp_path / "conversation.jsonl"
    history = ConversationHistory(HistoryStore(path))
    item = output("full", "before")
    kept = history.append(item, read_baselines=[baseline("before")])
    _, _, through = history.snapshot()
    history.rewrite([carried_row(kept, item)], through)
    history.close()
    restored = ConversationHistory(HistoryStore(path))
    try:
        assert (
            restored.read_context().lookup("/workspace/file.py", "text").content
            == "before"
        )
    finally:
        restored.close()


@pytest.mark.parametrize("replacement", ["summary", "before"])
def test_history_edit_removes_baseline_even_if_text_is_unchanged(
    tmp_path, replacement
):
    history = ConversationHistory(HistoryStore(tmp_path / "conversation.jsonl"))
    try:
        kept = history.append(
            output("full", "before"), read_baselines=[baseline("before")]
        )
        history.edit(kept, output("full", replacement))
        assert (
            history.read_context().lookup("/workspace/file.py", "text") is None
        )
        items, ids, through = history.snapshot()
        history.rewrite([carried_row(ids[0], items[0])], through)
        assert (
            history.read_context().lookup("/workspace/file.py", "text") is None
        )
    finally:
        history.close()


def test_replaced_carried_item_cannot_keep_old_metadata(tmp_path):
    history = ConversationHistory(HistoryStore(tmp_path / "conversation.jsonl"))
    try:
        kept = history.append(
            output("full", "before"), read_baselines=[baseline("before")]
        )
        _, _, through = history.snapshot()
        history.rewrite([carried_row(kept, output("full", "summary"))], through)
        assert (
            history.read_context().lookup("/workspace/file.py", "text") is None
        )
    finally:
        history.close()


def test_compaction_preserves_concurrent_tail_metadata(tmp_path):
    history = ConversationHistory(HistoryStore(tmp_path / "conversation.jsonl"))
    try:
        history.append({"role": "user", "content": "old"})
        _, _, through = history.snapshot()
        history.append(
            output("full", "before"), read_baselines=[baseline("before")]
        )
        history.rewrite(
            [item_row({"role": "developer", "content": "summary"})], through
        )
        assert (
            history.read_context().lookup("/workspace/file.py", "text").content
            == "before"
        )
    finally:
        history.close()


def test_two_ai_histories_do_not_share_read_baselines(tmp_path):
    first = ConversationHistory(HistoryStore(tmp_path / "first.jsonl"))
    second = ConversationHistory(HistoryStore(tmp_path / "second.jsonl"))
    try:
        first.append(
            output("full", "before"), read_baselines=[baseline("before")]
        )
        assert (
            first.read_context().lookup("/workspace/file.py", "text")
            is not None
        )
        assert (
            second.read_context().lookup("/workspace/file.py", "text") is None
        )
    finally:
        first.close()
        second.close()


class UnwritableHistoryStore(HistoryStore):
    def append(self, row):
        message = "journal write failed"
        raise OSError(message)


def test_failed_history_write_cannot_advance_baseline(tmp_path):
    history = ConversationHistory(
        UnwritableHistoryStore(tmp_path / "conversation.jsonl")
    )
    try:
        with pytest.raises(OSError, match="journal write failed"):
            history.append(
                output("full", "before"), read_baselines=[baseline("before")]
            )
        assert history.items() == ()
        assert (
            history.read_context().lookup("/workspace/file.py", "text") is None
        )
    finally:
        history.close()


def test_unjournalled_read_and_legacy_results_have_no_baseline(tmp_path):
    history = ConversationHistory(HistoryStore(tmp_path / "conversation.jsonl"))
    try:
        staged = history.read_context()
        staged.record("/workspace/file.py", "text", "before", digest("before"))
        history.append(output("legacy", "before"))
        assert (
            history.read_context().lookup("/workspace/file.py", "text") is None
        )
    finally:
        history.close()


def test_staging_does_not_share_mutable_metadata_with_callers():
    context = ReadContext()
    context.record("/workspace/file.py", "text", "before", digest("before"))
    published = context.updates
    published[0]["content"] = "tampered"
    assert context.updates[0]["content"] == "before"
    assert context.lookup("/workspace/file.py", "text").content == "before"


def test_history_owns_metadata_after_append(tmp_path):
    history = ConversationHistory(HistoryStore(tmp_path / "conversation.jsonl"))
    entries = [baseline("before")]
    try:
        history.append(output("full", "before"), read_baselines=entries)
        entries[0]["content"] = "tampered"
        entries.clear()
        assert (
            history.read_context().lookup("/workspace/file.py", "text").content
            == "before"
        )
    finally:
        history.close()


def test_retention_summary_invalidates_the_actual_read_row(tmp_path):
    path = tmp_path / "conversation.jsonl"
    history = ConversationHistory(HistoryStore(path))
    try:
        history.append(
            output("full", "before"), read_baselines=[baseline("before")]
        )
        result = execute_tool(
            RetentionTool(history),
            {"call_id": "full", "disposition": "summarize", "summary": "notes"},
        )
        assert not result.failed
        assert result.durable is not None
        record_retention(history, io.BytesIO(), result.durable)
        assert (
            history.read_context().lookup("/workspace/file.py", "text") is None
        )
    finally:
        history.close()
    restored = ConversationHistory(HistoryStore(path))
    try:
        assert (
            restored.read_context().lookup("/workspace/file.py", "text") is None
        )
    finally:
        restored.close()


def test_retention_keep_preserves_the_actual_read_row(tmp_path):
    history = ConversationHistory(HistoryStore(tmp_path / "conversation.jsonl"))
    try:
        history.append(
            output("full", "before"), read_baselines=[baseline("before")]
        )
        result = execute_tool(
            RetentionTool(history), {"call_id": "full", "disposition": "keep"}
        )
        assert not result.failed
        assert (
            history.read_context().lookup("/workspace/file.py", "text").content
            == "before"
        )
    finally:
        history.close()
