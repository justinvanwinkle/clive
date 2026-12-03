import json
from datetime import datetime
from datetime import timedelta
from datetime import UTC

import pytest

from clive.quota_snapshots import QuotaSnapshots
from clive.quotas import format_quotas
from clive.quotas import QuotaObservation
from clive.quotas import QuotaResult


def _result(used, reset="2026-01-02T00:00:00Z", provider="codex"):
    window = QuotaObservation(
        "session", "5h", 18000, used, reset, legacy_label="5h"
    )
    return QuotaResult(provider, "ok", windows=(window,))


def _capture(store, result, now, lookback=60):
    projections = store.capture((result,), now, lookback_seconds=(lookback,))
    return projections[result.provider, result.windows[0]]


def _records(path, provider="codex"):
    return json.loads(path.read_text())["series"][provider]["session"]


def test_history_accumulates_without_returning_current_sample(tmp_path):
    path = tmp_path / "snapshots.json"
    now = datetime(2026, 1, 1, tzinfo=UTC)
    store = QuotaSnapshots(path, max_samples=8)
    reset = "2026-01-01T04:00:00Z"
    assert (
        _capture(store, _result(10, reset), now)["lookback_rates_per_day"] == {}
    )
    second = _capture(store, _result(20, reset), now + timedelta(hours=1))
    third = _capture(store, _result(40, reset), now + timedelta(hours=2))
    assert second["lookback_rates_per_day"] == {"1m": 240.0}
    assert third["lookback_rates_per_day"] == {"1m": 480.0}
    assert [r["used"] for r in _records(path)] == [10, 20, 40]


def test_legacy_record_is_loaded_as_history_and_naive_time_is_utc(tmp_path):
    path = tmp_path / "snapshots.json"
    path.write_text(
        json.dumps({
            "codex": {
                "5h": {
                    "used": 10,
                    "reset": "2026-01-01T04:00:00Z",
                    "at": "2026-01-01T00:00:00",
                }
            }
        })
    )
    store = QuotaSnapshots(path, max_samples=8)
    projection = _capture(
        store,
        _result(20, "2026-01-01T05:00:00+01:00"),
        datetime(2026, 1, 1, 1, tzinfo=UTC),
    )
    assert projection["lookback_rates_per_day"] == {"1m": 240.0}
    assert [record["used"] for record in _records(path)] == [10, 20]


@pytest.mark.parametrize("max_samples", [2, 3, 8])
def test_history_cap_preserves_earliest_latest_and_chronology(
    tmp_path, max_samples
):
    path = tmp_path / "snapshots.json"
    store = QuotaSnapshots(path, max_samples=max_samples)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    for index in range(30):
        store.capture((_result(index),), now + timedelta(minutes=index))
    records = _records(path)
    assert len(records) <= max_samples
    assert records[0]["used"] == 0
    assert records[-1]["used"] == 29
    assert [record["used"] for record in records] == sorted(
        record["used"] for record in records
    )


def test_reset_and_usage_decrease_start_new_active_baseline_and_keep_history(
    tmp_path,
):
    path = tmp_path / "snapshots.json"
    store = QuotaSnapshots(path, max_samples=8)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    reset = "2026-01-01T04:00:00Z"
    store.capture((_result(40, reset),), now, lookback_seconds=(60,))
    second = _capture(store, _result(20, reset), now + timedelta(minutes=1))
    third = _capture(store, _result(30, reset), now + timedelta(minutes=2))
    fourth = _capture(store, _result(10, reset), now + timedelta(minutes=3))
    after_reset = _capture(
        store, _result(5, "2026-01-01T09:00:00Z"), now + timedelta(minutes=4)
    )
    assert second["trend"] is None
    assert third["lookback_rates_per_day"] == {"1m": 14400.0}
    assert fourth["trend"] is None
    assert after_reset["lookback_rates_per_day"] == {}
    records = _records(path)
    assert [r["used"] for r in records] == [40, 20, 30, 10, 5]
    assert [r["color"] for r in records] == [
        "red",
        "green",
        "red",
        "green",
        "green",
    ]
    assert records[2]["at_risk"] is True
    assert records[2]["lookback_rates_per_day"] == {"1m": 14400.0}
    assert records[2]["projected_used_percent"] is not None


def test_subsecond_or_minute_reset_jitter_preserves_active_baseline(tmp_path):
    path = tmp_path / "snapshots.json"
    store = QuotaSnapshots(path, max_samples=8)
    now = datetime(2026, 11, 6, 7, 0, tzinfo=UTC)
    store.capture(
        (
            _result(
                34, "2026-11-06T09:59:59.536421+00:00", provider="anthropic"
            ),
        ),
        now,
    )
    projection = _capture(
        store,
        _result(35, "2026-11-06T10:00:00.112890+00:00", provider="anthropic"),
        now + timedelta(minutes=5),
    )
    assert projection["lookback_rates_per_day"] == {"1m": 288.0}


def test_failed_provider_does_not_discard_its_history(tmp_path):
    path = tmp_path / "snapshots.json"
    store = QuotaSnapshots(path, max_samples=8)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    store.capture((_result(10), _result(20, provider="meta")), now)
    store.capture(
        (_result(30), QuotaResult("meta", "failed")), now + timedelta(minutes=1)
    )
    assert _records(path, "meta")[0]["used"] == 20


def test_backwards_or_duplicate_clock_does_not_replace_newer_history(tmp_path):
    path = tmp_path / "snapshots.json"
    store = QuotaSnapshots(path, max_samples=8)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    store.capture((_result(10),), now)
    store.capture((_result(20),), now + timedelta(hours=1))
    for at in (now + timedelta(minutes=30), now + timedelta(hours=1)):
        _capture(store, _result(5), at)
        assert [r["used"] for r in _records(path)] == [10, 20]


@pytest.mark.parametrize("content", ["invalid", "[]", '{"codex": []}'])
def test_corrupt_cache_recovers_with_current_sample(tmp_path, content):
    path = tmp_path / "snapshots.json"
    path.write_text(content)
    store = QuotaSnapshots(path, max_samples=8)
    projection = _capture(store, _result(10), datetime(2026, 1, 1, tzinfo=UTC))
    assert projection["lookback_rates_per_day"] == {}
    assert _records(path)[0]["used"] == 10


def test_invalid_records_are_ignored_without_losing_valid_history(tmp_path):
    path = tmp_path / "snapshots.json"
    record = {
        "used": 10,
        "reset": "2026-01-02T00:00:00Z",
        "at": "2026-01-01T00:00:00Z",
    }
    path.write_text(
        json.dumps({
            "codex": {
                "5h": [
                    None,
                    {},
                    {**record, "used": True},
                    {**record, "used": float("inf")},
                    {**record, "used": -1},
                    {**record, "at": "invalid"},
                    record,
                ]
            }
        })
    )
    store = QuotaSnapshots(path, max_samples=8)
    _capture(store, _result(20), datetime(2026, 1, 1, 1, tzinfo=UTC))
    assert [r["used"] for r in _records(path)] == [10, 20]


def test_renamed_observation_reuses_projection_history_and_color(tmp_path):
    path = tmp_path / "snapshots.json"
    store = QuotaSnapshots(path, max_samples=8)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    reset = "2026-01-01T05:00:00Z"
    store.capture((_result(40, reset),), now)
    renamed = QuotaObservation("session", "New label", 18000, 60, reset)
    result = QuotaResult("codex", "ok", windows=(renamed,))
    at = now + timedelta(hours=1)
    projections = store.capture((result,), at, lookback_seconds=(3600,))
    projection = projections["codex", renamed]
    assert projection["lookback_rates_per_day"] == {"1h": 480.0}
    assert projection["at_risk"] is _records(path)[-1]["at_risk"] is True
    output = format_quotas(
        (result,), color=True, now=at, projections=projections
    )
    assert "New label" in output
    assert "\x1b[38;2;224;108;117m   60%" in output


def test_equal_display_labels_keep_distinct_series_and_unclaimed_legacy(
    tmp_path,
):
    path = tmp_path / "snapshots.json"
    store = QuotaSnapshots(path, max_samples=8)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    reset = "2026-01-01T04:00:00Z"
    legacy = {"used": 10, "reset": reset, "at": now.isoformat()}
    path.write_text(json.dumps({"codex": {"5h": legacy}}))
    first = _result(20, reset).windows[0]
    second = QuotaObservation(
        "reserve", "5h", 18000, 50, reset, legacy_label="5h"
    )
    at = now + timedelta(hours=1)
    result = QuotaResult("codex", "ok", windows=(first, second))
    projections = store.capture((result,), at, lookback_seconds=(3600,))
    assert projections["codex", first]["lookback_rates_per_day"] == {}
    assert projections["codex", second]["lookback_rates_per_day"] == {}
    saved = json.loads(path.read_text())
    assert saved["series"]["codex"]["session"][0]["used"] == 20
    assert saved["series"]["codex"]["reserve"][0]["used"] == 50
    assert saved["legacy"]["codex"]["5h"] == [legacy]


@pytest.mark.parametrize(("duration", "capacity"), [(7200, 100), (18000, 200)])
def test_changed_duration_or_capacity_does_not_reuse_samples(
    tmp_path, duration, capacity
):
    path = tmp_path / "snapshots.json"
    store = QuotaSnapshots(path, max_samples=8)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    reset = "2026-01-01T02:00:00Z"
    _capture(store, _result(10, reset), now)
    window = QuotaObservation("session", "5h", duration, 35, reset, capacity)
    result = QuotaResult("codex", "ok", windows=(window,))
    projection = _capture(store, result, now + timedelta(minutes=30))
    assert projection["lookback_rates_per_day"] == {}
    assert _records(path)[-1]["duration_seconds"] == duration
    assert _records(path)[-1]["scale"] == capacity


def test_unwritable_history_still_returns_current_projection(tmp_path):
    not_directory = tmp_path / "file"
    not_directory.touch()
    store = QuotaSnapshots(not_directory / "snapshots.json", max_samples=8)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    projection = _capture(store, _result(75, "2026-01-01T02:00:00Z"), now)
    assert projection["at_risk"] is True
    assert projection["lookback_rates_per_day"] == {}
