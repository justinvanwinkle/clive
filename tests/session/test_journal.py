import json
import os
import resource
import signal
import stat
import tempfile
from copy import deepcopy

import pytest

from clive.session.journal import carried_row
from clive.session.journal import HistoryStore
from clive.session.journal import item_row


def _output_item(call_id, output):
    return {
        "type": "function_call_output",
        "call_id": call_id,
        "output": output,
    }


def test_journal_replays_appends_and_edits_on_reload(tmp_path, make_history):
    path = tmp_path / "conversation.jsonl"
    history = make_history(path)
    history.append({"role": "user", "content": "ask"})
    row_id = history.append(_output_item("c1", "x" * 100))
    history.edit(row_id, _output_item("c1", "summarized"))
    history.close()

    reloaded = make_history(path)

    assert reloaded.items() == (
        {"role": "user", "content": "ask"},
        _output_item("c1", "summarized"),
    )


@pytest.mark.parametrize("rewrite", [False, True])
def test_failed_append_stays_absent_after_later_append_and_reload(
    tmp_path, make_history, rewrite
):
    path = tmp_path / "conversation.jsonl"
    history = make_history(path)
    first = {"role": "user", "content": "first"}
    last = {"role": "user", "content": "last"}
    row = history.append(first)
    if rewrite:
        history.rewrite([carried_row(row, first)], row)

    limits = resource.getrlimit(resource.RLIMIT_FSIZE)
    previous = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    try:
        # Allow part of the row to reach the file, but not the whole row.
        resource.setrlimit(
            resource.RLIMIT_FSIZE, (path.stat().st_size + 128, limits[1])
        )
        with pytest.raises(OSError):
            history.append({"role": "user", "content": "x" * 4096})
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)
        signal.signal(signal.SIGXFSZ, previous)

    history.append(last)
    assert history.items() == (first, last)
    history.close()
    assert make_history(path).items() == (first, last)


def test_edit_leaves_the_item_it_replaces_unmutated(history):
    """Threads share journalled dicts, so an edit must build a new one."""
    original = _output_item("c1", "verbatim")
    row_id = history.append(original)

    history.edit(row_id, _output_item("c1", "summarized"))

    assert original["output"] == "verbatim"
    assert history.items()[0]["output"] == "summarized"


def test_edit_for_a_compacted_item_is_journalled_and_ignored(
    tmp_path, make_history
):
    path = tmp_path / "conversation.jsonl"
    history = make_history(path)
    row_id = history.append(_output_item("c1", "verbatim"))
    kept = history.append({"role": "user", "content": "recent"})
    summary = {"role": "developer", "content": "summary"}
    _, _, through = history.snapshot()
    history.rewrite(
        [
            item_row(summary),
            carried_row(kept, {"role": "user", "content": "recent"}),
        ],
        through,
    )

    history.edit(row_id, _output_item("c1", "summarized"))
    history.close()

    assert make_history(path).items() == (
        summary,
        {"role": "user", "content": "recent"},
    )


def test_rewrite_keeps_rows_appended_after_the_caller_read_the_journal(
    tmp_path, make_history
):
    path = tmp_path / "conversation.jsonl"
    history = make_history(path)
    old = history.append({"role": "user", "content": "old"})
    _, _, through = history.snapshot()
    compacted = [
        item_row({"role": "developer", "content": "summary"}),
        carried_row(old, {"role": "user", "content": "old"}),
    ]
    concurrent = {"role": "user", "content": "arrived while summarizing"}
    history.append(concurrent)

    history.rewrite(compacted, through)
    history.close()

    assert make_history(path).items() == (
        {"role": "developer", "content": "summary"},
        {"role": "user", "content": "old"},
        concurrent,
    )


@pytest.mark.parametrize("conflict", ["missing boundary", "out of order"])
def test_rewrite_conflict_preserves_current_journal(
    tmp_path, make_history, conflict
):
    path = tmp_path / "conversation.jsonl"
    history = make_history(path)
    first = {"role": "user", "content": "first"}
    second = {"role": "assistant", "content": "second"}
    first_id = history.append(first)
    second_id = history.append(second)
    if conflict == "missing boundary":
        summary = {"role": "developer", "content": "installed summary"}
        history.rewrite([item_row(summary)], second_id)
        candidate = [item_row({"role": "developer", "content": "stale"})]
    else:
        candidate = [
            carried_row(second_id, second),
            carried_row(first_id, first),
        ]
    history.append({"role": "user", "content": "new work"})
    current_items = history.items()
    current_bytes = path.read_bytes()

    with pytest.raises(OSError, match=conflict):
        history.rewrite(candidate, second_id)

    assert history.items() == current_items
    assert path.read_bytes() == current_bytes
    history.close()
    assert make_history(path).items() == current_items


def test_rewrite_bounds_the_file_to_the_rows_it_keeps(tmp_path, make_history):
    path = tmp_path / "conversation.jsonl"
    history = make_history(path)
    for index in range(20):
        history.append({
            "role": "user",
            "content": f"turn {index} " + "x" * 500,
        })
    grown = path.stat().st_size

    _, _, through = history.snapshot()
    history.rewrite(
        [item_row({"role": "developer", "content": "summary"})], through
    )
    history.close()

    assert path.stat().st_size < grown
    assert len(path.read_text().splitlines()) == 1


def test_rewrite_syncs_the_directory_after_replace(
    tmp_path, monkeypatch, make_history
):
    path = tmp_path / "conversation.jsonl"
    history = make_history(path)
    history.append({"role": "user", "content": "old"})
    _, _, through = history.snapshot()
    calls = []
    real_replace = os.replace

    def record_fsync(descriptor):
        mode = os.fstat(descriptor).st_mode
        kind = "directory" if stat.S_ISDIR(mode) else "file"
        calls.append(f"fsync {kind}")

    def record_replace(source, destination):
        calls.append("replace")
        real_replace(source, destination)

    monkeypatch.setattr(os, "fsync", record_fsync)
    monkeypatch.setattr(os, "replace", record_replace)

    history.rewrite(
        [item_row({"role": "developer", "content": "summary"})], through
    )
    history.close()

    assert calls == ["fsync file", "replace", "fsync directory"]


@pytest.mark.parametrize(
    "tail", [b'{"id": "abc", "item": {"role": "us', b'{"text":"\xe2\x82']
)
def test_append_survives_reopening_after_torn_final_line(
    tmp_path, make_history, tail
):
    path = tmp_path / "conversation.jsonl"
    history = make_history(path)
    complete = {"role": "user", "content": "complete"}
    history.append(complete)
    history.close()
    with path.open("ab") as journal:
        journal.write(tail)

    recovered = make_history(path)
    assert recovered.items() == (complete,)
    next_item = {"role": "user", "content": "after recovery"}
    recovered.append(next_item)
    recovered.close()

    assert make_history(path).items() == (complete, next_item)


def test_append_preserves_complete_final_record_without_newline(
    tmp_path, make_history
):
    path = tmp_path / "conversation.jsonl"
    first = {"role": "user", "content": "first"}
    path.write_text(json.dumps(first), encoding="utf-8")
    history = make_history(path)
    second = {"role": "assistant", "content": "second"}
    history.append(second)
    history.close()

    assert make_history(path).items() == (first, second)


@pytest.mark.parametrize("record", [None, {"id": "broken", "item": None}])
def test_malformed_journal_record_is_reported_without_loading_it(
    tmp_path, make_history, caplog, record
):
    path = tmp_path / "conversation.jsonl"
    valid = {"role": "user", "content": "still readable"}
    lines = f"{json.dumps(record)}\n{json.dumps(valid)}\n"
    path.write_text(lines, encoding="utf-8")

    assert make_history(path).items() == (valid,)
    assert str(path) in caplog.text
    assert "line 1" in caplog.text


def test_rewrite_staging_failure_keeps_original_journal_writable(
    tmp_path, make_history, monkeypatch
):
    path = tmp_path / "conversation.jsonl"
    history = make_history(path)
    original = {"role": "user", "content": "old"}
    through = history.append(original)
    summary = {"role": "developer", "content": "summary"}

    def cannot_stage(*_args, **_kwargs):
        message = "could not stage journal"
        raise OSError(message)

    with monkeypatch.context() as patch:
        patch.setattr(tempfile, "mkstemp", cannot_stage)
        patch.setattr(tempfile, "NamedTemporaryFile", cannot_stage)
        with pytest.raises(OSError, match="could not stage journal"):
            history.rewrite([item_row(summary)], through)

    following = {"role": "user", "content": "next"}
    history.append(following)
    assert history.items() == (original, following)
    history.close()
    assert make_history(path).items() == (original, following)


def test_rewrite_directory_sync_failure_keeps_installed_history_consistent(
    tmp_path, make_history, monkeypatch
):
    path = tmp_path / "conversation.jsonl"
    history = make_history(path)
    through = history.append({"role": "user", "content": "old"})
    summary = {"role": "developer", "content": "summary"}
    fsync = os.fsync

    def cannot_sync_directory(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            message = "directory sync failed"
            raise OSError(message)
        fsync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", cannot_sync_directory)
        with pytest.raises(OSError, match="directory sync failed"):
            history.rewrite([item_row(summary)], through)

    assert history.items() == (summary,)
    assert history.snapshot()[0] == (summary,)
    following = {"role": "user", "content": "next"}
    history.append(following)
    history.close()
    assert make_history(path).items() == (summary, following)


def test_a_conversation_of_bare_items_still_loads(tmp_path, make_history):
    path = tmp_path / "conversation.jsonl"
    items = [{"role": "user"}, {"role": "assistant"}]
    path.write_text("".join(f"{json.dumps(item)}\n" for item in items))

    assert make_history(path).items() == tuple(items)


def test_find_output_locates_the_row_holding_a_tool_result(history):
    history.append({"role": "user", "content": "ask"})
    row_id = history.append(_output_item("c9", "result"))

    found_id, found_item = history.find_output("c9")

    assert found_id == row_id
    assert found_item == _output_item("c9", "result")
    assert history.find_output("missing") == (None, None)


def _message(text):
    return {"role": "user", "content": [{"type": "input_text", "text": text}]}


def test_history_ignores_later_mutation_of_the_appended_item(history):
    item = _message("ask")

    history.append(item)
    item["role"] = "assistant"
    item["content"][0]["text"] = "changed"

    stored = history.items()[0]
    assert stored["role"] == "user"
    assert stored["content"][0]["text"] == "ask"


def test_stored_items_reject_mutation_at_every_depth(history):
    history.append(_message("ask"))

    stored = history.items()[0]

    with pytest.raises(TypeError):
        stored["role"] = "assistant"
    with pytest.raises(TypeError):
        del stored["role"]
    with pytest.raises(TypeError):
        stored.update(role="assistant")
    with pytest.raises(TypeError):
        stored["content"][0]["text"] = "changed"
    with pytest.raises(TypeError):
        stored["content"].append({"type": "input_text", "text": "more"})


def test_stored_rows_reject_mutation(tmp_path):
    store = HistoryStore(tmp_path / "conversation.jsonl")
    try:
        store.append(item_row(_message("ask")))
        rows = store.rows()

        with pytest.raises(TypeError):
            rows[0]["id"] = "forged"
        with pytest.raises(TypeError):
            rows[0]["item"]["role"] = "assistant"
    finally:
        store.close()


def test_reloaded_items_reject_mutation(tmp_path, make_history):
    path = tmp_path / "conversation.jsonl"
    history = make_history(path)
    history.append(_message("ask"))
    history.close()

    reloaded = make_history(path)

    with pytest.raises(TypeError):
        reloaded.items()[0]["content"][0]["text"] = "changed"


def test_rewritten_rows_reject_mutation(tmp_path, make_history):
    path = tmp_path / "conversation.jsonl"
    history = make_history(path)
    history.append(_message("first"))
    items, row_ids, through = history.snapshot()

    history.rewrite([carried_row(row_ids[0], dict(items[0]))], through)

    with pytest.raises(TypeError):
        history.items()[0]["content"][0]["text"] = "changed"


def test_frozen_items_deep_copy_into_mutable_structures(history):
    history.append(_message("ask"))

    copied = deepcopy(history.items()[0])
    copied["content"][0]["text"] = "changed"

    assert history.items()[0]["content"][0]["text"] == "ask"
