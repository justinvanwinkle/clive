import fcntl
import json
import logging
import math
import os
from collections import Counter
from pathlib import Path

from clive.constants import QUOTA_USAGE_JITTER_PERCENT
from clive.providers.private_file import write_private_json
from clive.quotas import evaluate_quota_window
from clive.quotas import project_quotas
from clive.quotas import same_quota_reset
from clive.quotas import utc_timestamp

log = logging.getLogger(__name__)


class QuotaSnapshots:
    def __init__(self, path, *, max_samples):
        if max_samples < 2:
            message = "quota history requires at least two samples"
            raise ValueError(message)
        self._path = Path(path)
        self._max_samples = max_samples

    def capture(self, results, now, *, lookback_seconds=()):
        results = tuple(results)
        if not any(
            result.status == "ok" and any(map(_has_sample, result.windows))
            for result in results
        ):
            return project_quotas(results, now)
        projections = None
        try:
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock_path = self._path.with_suffix(".lock")
            descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(descriptor, "wb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                series, legacy = self._read()
                projections = self._project(
                    results, now, lookback_seconds, series, legacy
                )
                write_private_json(
                    self._path,
                    {"version": 2, "series": series, "legacy": legacy},
                )
        except OSError as error:
            log.warning(
                "Cannot update quota snapshots %s: %s", self._path, error
            )
        if projections is None:
            return project_quotas(results, now)
        return projections

    def _project(self, results, now, lookbacks, series, legacy):
        projections = {}
        for result in results:
            provider = result.provider
            saved = series.setdefault(provider, {})
            old = legacy.get(provider, {})
            counts = Counter(window.legacy_label for window in result.windows)
            ids = Counter(window.allowance_id for window in result.windows)
            for window in result.windows:
                key = window.allowance_id
                is_recordable = (
                    result.status == "ok"
                    and _has_sample(window)
                    and ids[key] == 1
                )
                if not is_recordable:
                    projections[provider, window] = evaluate_quota_window(
                        window, now
                    )
                    continue
                label = window.legacy_label
                if key not in saved and counts[label] == 1 and label in old:
                    saved[key] = old.pop(label)
                records = saved.get(key, [])
                eligible = _active_history(records, window, now)
                projection = evaluate_quota_window(
                    window, now, eligible, lookbacks
                )
                projections[provider, window] = projection
                if records and utc_timestamp(records[-1]["at"]) >= now:
                    # Another invocation may have collected later.
                    continue
                record = {
                    **projection,
                    "used": window.used_points,
                    "duration_seconds": window.duration_seconds,
                    "reset": window.reset_at,
                    "at": now.isoformat(),
                }
                del record["trend"]
                if window.reset_times:
                    record["resets"] = list(window.reset_times)
                saved[key] = self._bounded([*records, record])
        return projections

    def _bounded(self, records):
        if len(records) <= self._max_samples:
            return records
        last = len(records) - 1
        # Leave room for new samples instead of repeatedly dropping the middle.
        retained = max(2, (self._max_samples + 1) // 2)
        return [
            records[round(index * last / (retained - 1))]
            for index in range(retained)
        ]

    def _read(self):
        try:
            document = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(document, dict):
                message = "quota snapshots must be an object"
                raise ValueError(message)
            if document.get("version") == 2:
                return (
                    self._decode_series(document.get("series")),
                    self._decode_series(document.get("legacy")),
                )
            return {}, self._decode_series(document)
        except FileNotFoundError:
            return {}, {}
        except (OSError, ValueError) as error:
            log.warning("Cannot load quota snapshots %s: %s", self._path, error)
            return {}, {}

    def _decode_series(self, document):
        result = {}
        if not isinstance(document, dict):
            return result
        for provider, windows in document.items():
            if not isinstance(windows, dict):
                continue
            valid = {}
            for key, records in windows.items():
                if isinstance(records, dict):
                    records = [records]
                if not isinstance(records, list):
                    continue
                by_time = {}
                for record in records:
                    if _valid_record(record):
                        by_time.setdefault(utc_timestamp(record["at"]), record)
                if by_time:
                    history = [by_time[at] for at in sorted(by_time)]
                    valid[key] = self._bounded(history)
            if valid:
                result[provider] = valid
        return result


def _has_sample(window):
    return (
        window.allowance_id is not None
        and window.reset_at is not None
        and utc_timestamp(window.reset_at) is not None
        and 0 <= window.used_points <= window.capacity_points
    )


def _active_history(records, window, now_at):
    jitter = window.capacity_points * (QUOTA_USAGE_JITTER_PERCENT / 100.0)
    eligible = []
    for sample in records:
        sample_at = utc_timestamp(sample["at"])
        if sample_at >= now_at:
            continue
        if not same_quota_reset(sample["reset"], window.reset_at):
            continue
        if sample.get("scale", 100) != window.capacity_points:
            eligible = []
            continue
        duration = sample.get("duration_seconds")
        if duration is not None and duration != window.duration_seconds:
            eligible = []
            continue
        if eligible and sample["used"] < eligible[-1]["used"] - jitter:
            eligible = []
        eligible.append(sample)
    return eligible


def _valid_record(record):
    if not isinstance(record, dict):
        return False
    used = record.get("used")
    reset = record.get("reset")
    at = record.get("at")
    return (
        not isinstance(used, bool)
        and isinstance(used, int | float)
        and math.isfinite(used)
        and used >= 0
        and isinstance(reset, str)
        and isinstance(at, str)
        and utc_timestamp(at) is not None
    )
