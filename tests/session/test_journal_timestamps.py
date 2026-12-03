import json
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from datetime import UTC

import pytest

from clive.session.conversation import ConversationHistory
from clive.session.journal import carried_row
from clive.session.journal import edit_row
from clive.session.journal import HistoryStore
from clive.session.journal import item_row


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def message(text):
    return {"role": "user", "content": text}


def read_rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_append_and_edit_record_utc_time_outside_provider_item(tmp_path):
    path = tmp_path / "conversation.jsonl"
    clock = Clock(datetime(2026, 10, 26, 12, tzinfo=UTC))
    store = HistoryStore(path, clock=clock)
    history = ConversationHistory(store)
    try:
        target = history.append(message("original"))
        clock.now += timedelta(seconds=2)
        history.edit(target, message("edited"))
        rows = store.rows()
        assert rows[0]["timestamp"] == "2026-10-26T12:00:00.000000+00:00"
        assert rows[1]["timestamp"] == "2026-10-26T12:00:02.000000+00:00"
        assert rows[1]["edit"] == target
        assert history.items() == (message("edited"),)
        assert "timestamp" not in rows[0]["item"]
    finally:
        history.close()
    assert read_rows(path) == list(rows)
    reloaded = HistoryStore(path, clock=clock)
    try:
        assert reloaded.rows() == rows
    finally:
        reloaded.close()


def test_timestamp_is_captured_when_appended_not_when_row_is_prepared(tmp_path):
    row = item_row(message("prepared"))
    clock = Clock(datetime(2026, 10, 26, 12, tzinfo=UTC))
    store = HistoryStore(tmp_path / "history.jsonl", clock=clock)
    try:
        clock.now += timedelta(hours=1)
        store.append(row)
        assert store.rows()[0]["timestamp"] == (
            "2026-10-26T13:00:00.000000+00:00"
        )
        assert "timestamp" not in row
    finally:
        store.close()


def test_aware_clock_is_normalized_to_utc(tmp_path):
    clock = Clock(
        datetime(
            2026,
            10,
            26,
            14,
            30,
            12,
            123456,
            tzinfo=timezone(timedelta(hours=2, minutes=30)),
        )
    )
    store = HistoryStore(tmp_path / "history.jsonl", clock=clock)
    try:
        store.append(item_row(message("normalized")))
        assert store.rows()[0]["timestamp"] == (
            "2026-10-26T12:00:12.123456+00:00"
        )
    finally:
        store.close()


def test_naive_clock_fails_before_appending(tmp_path):
    clock = Clock(datetime(2026, 10, 26, 12, tzinfo=UTC).replace(tzinfo=None))
    path = tmp_path / "history.jsonl"
    store = HistoryStore(path, clock=clock)
    try:
        with pytest.raises(ValueError, match="timezone-aware"):
            store.append(item_row(message("not saved")))
        assert store.rows() == ()
        assert path.read_text() == ""
    finally:
        store.close()


def test_legacy_rows_keep_unknown_times_on_load_and_rewrite(tmp_path):
    path = tmp_path / "history.jsonl"
    legacy = message("bare legacy")
    structured = {"id": "old", "item": message("structured legacy")}
    path.write_text(f"{json.dumps(legacy)}\n{json.dumps(structured)}\n")
    original_bytes = path.read_bytes()
    store = HistoryStore(path)
    try:
        loaded = store.rows()
        assert all("timestamp" not in row for row in loaded)
        assert path.read_bytes() == original_bytes
        compacted = [carried_row(row["id"], row["item"]) for row in loaded]
        store.rewrite(compacted, loaded[-1]["id"])
        assert all("timestamp" not in row for row in store.rows())
    finally:
        store.close()
    assert all("timestamp" not in row for row in read_rows(path))


def test_rewrite_preserves_retained_times_and_dates_only_new_summary(tmp_path):
    path = tmp_path / "history.jsonl"
    clock = Clock(datetime(2026, 10, 26, 12, tzinfo=UTC))
    store = HistoryStore(path, clock=clock)
    old = item_row(message("old"))
    retained = item_row(message("retained"))
    try:
        store.append(old)
        clock.now += timedelta(seconds=1)
        store.append(retained)
        through = retained["id"]
        retained_time = store.rows()[1]["timestamp"]
        clock.now += timedelta(seconds=1)
        concurrent = edit_row(retained["id"], message("concurrent edit"))
        store.append(concurrent)
        concurrent_row = store.rows()[-1]
        clock.now += timedelta(seconds=1)
        compacted = [
            item_row({"role": "developer", "content": "summary"}),
            carried_row(retained["id"], retained["item"]),
        ]
        rewritten = store.rewrite(compacted, through)
        assert rewritten[0]["timestamp"] == ("2026-10-26T12:00:03.000000+00:00")
        assert rewritten[1]["timestamp"] == retained_time
        assert rewritten[2] == concurrent_row
    finally:
        store.close()
    assert read_rows(path) == list(rewritten)


def test_rewrite_keeps_original_timestamp_when_materializing_an_edit(tmp_path):
    clock = Clock(datetime(2026, 10, 26, 12, tzinfo=UTC))
    store = HistoryStore(tmp_path / "history.jsonl", clock=clock)
    history = ConversationHistory(store)
    try:
        target = history.append(message("original"))
        original_time = store.rows()[0]["timestamp"]
        clock.now += timedelta(seconds=1)
        history.edit(target, message("smaller"))
        items, ids, through = history.snapshot()
        clock.now += timedelta(seconds=1)
        history.rewrite([carried_row(ids[0], items[0])], through)
        assert store.rows()[0]["timestamp"] == original_time
        assert history.items() == (message("smaller"),)
    finally:
        history.close()
