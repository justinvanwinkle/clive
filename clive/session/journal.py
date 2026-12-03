import hashlib
import json
import logging
import os
import secrets
import tempfile
import threading
from copy import deepcopy
from datetime import datetime
from datetime import UTC
from pathlib import Path

from clive.constants import COMPACTION_SUMMARY_PREFIX
from clive.constants import FROZEN_ROW_MESSAGE
from clive.constants import ROW_EDIT_KEY
from clive.constants import ROW_ID_BYTES
from clive.constants import ROW_ID_KEY
from clive.constants import ROW_ITEM_KEY

log = logging.getLogger(__name__)


class FrozenMap(dict):
    """A journal mapping that refuses in-place edits.

    Rows and the items inside them are read by every thread that sends a
    request, replays history, or plans a compaction, and none of them
    holds the store's lock while reading. Refusing mutation here turns a
    race that would otherwise diverge memory from the file into a
    TypeError at the line that tried it. A `dict` subclass keeps the JSON
    encoder and every `isinstance` check working unchanged.
    """

    def __copy__(self):
        return dict(self)

    def __deepcopy__(self, memo):
        # A caller that deep-copies wants something it may change.
        return {key: deepcopy(value, memo) for key, value in self.items()}

    def _reject(self, *arguments, **keywords):
        raise TypeError(FROZEN_ROW_MESSAGE)

    __setitem__ = _reject
    __delitem__ = _reject
    __ior__ = _reject
    clear = _reject
    pop = _reject
    popitem = _reject
    setdefault = _reject
    update = _reject


class FrozenList(list):
    """A journal sequence that refuses in-place edits. See `FrozenMap`."""

    def __copy__(self):
        return list(self)

    def __deepcopy__(self, memo):
        return [deepcopy(value, memo) for value in self]

    def _reject(self, *arguments, **keywords):
        raise TypeError(FROZEN_ROW_MESSAGE)

    __setitem__ = _reject
    __delitem__ = _reject
    __iadd__ = _reject
    __imul__ = _reject
    append = _reject
    clear = _reject
    extend = _reject
    insert = _reject
    pop = _reject
    remove = _reject
    reverse = _reject
    sort = _reject


def freeze(value):
    """Copy `value` into structures no reader can change.

    Freezing copies, so the caller keeps its own mutable object and the
    journal keeps a snapshot of what it said at append time.
    """
    if isinstance(value, FrozenMap | FrozenList):
        return value
    if isinstance(value, dict):
        return FrozenMap((key, freeze(item)) for key, item in value.items())
    if isinstance(value, list | tuple):
        return FrozenList(freeze(item) for item in value)
    return value


def new_row_id():
    return secrets.token_hex(ROW_ID_BYTES)


def item_row(item, *, read_baselines=(), row_id=None, kind="item"):
    return carried_row(
        new_row_id() if row_id is None else row_id,
        item,
        read_baselines=read_baselines,
        kind=kind,
    )


def carried_row(row_id, item, *, read_baselines=(), kind="item"):
    row = {ROW_ID_KEY: row_id, ROW_ITEM_KEY: item, "kind": kind}
    if read_baselines:
        row["read_baselines"] = [dict(entry) for entry in read_baselines]
    return freeze(row)


def edit_row(target_id, item):
    return freeze({
        ROW_ID_KEY: new_row_id(),
        ROW_EDIT_KEY: target_id,
        ROW_ITEM_KEY: item,
    })


def retention_row(item, target_id, replacement):
    row = item_row(item, kind="retention")
    if replacement is None:
        return row
    edit = {ROW_EDIT_KEY: target_id, ROW_ITEM_KEY: replacement}
    return freeze({**row, "replacement": edit})


class JournalRewriteConflict(OSError):
    """The proposed rewrite cannot be merged into the current journal."""


class JournalFinalizeError(OSError):
    """The replacement is installed, but finalizing it failed."""


class HistoryStore:
    """Own every read and write of one AI's journal file.

    The file is read once, at construction. Afterwards the row list held
    here is the only copy anyone reads, so no caller can observe a line
    that is still being written or a file that is being replaced. Every
    method is safe to call from any thread; the lock, not the calling
    thread, is what serializes access.
    """

    def __init__(self, path, *, clock=lambda: datetime.now(UTC)):
        self._path = os.fspath(path)
        self._clock = clock
        self._lock = threading.Lock()
        journal = open(self._path, "a+b")
        try:
            self._rows = _recover_rows(journal)
            # Buffer the startup scan, not appends: a failed append must
            # never leave bytes for the next write or close to flush.
            self._log = journal.detach()
        except BaseException:
            journal.close()
            raise
        log.debug(
            "history store opened path=%s rows=%d", self._path, len(self._rows)
        )

    def rows(self):
        with self._lock:
            return tuple(self._rows)

    def append(self, row):
        row = freeze(row)
        with self._lock:
            row = self._timestamped(row)
            offset = self._log.seek(0, os.SEEK_END)
            try:
                _write_row(self._log, row)
            except OSError:
                try:
                    self._log.truncate(offset)
                except OSError:
                    self._log.close()
                    raise
                raise
            self._rows.append(row)

    def rewrite(self, compacted, through):
        """Replace the journal with `compacted` plus any concurrent tail.

        `through` is the id of the last row the caller read. It is what
        separates a row the caller decided to drop from one that was
        appended after it looked; both are absent from `compacted`, and
        nothing else in the journal distinguishes them.

        The lock is held across the whole operation. An append writes
        through the open handle, so one arriving midway would otherwise
        land in the file about to be replaced and survive only in memory.
        If finalizing the replacement fails, the new rows are still installed.
        """
        with self._lock:
            existing = {row[ROW_ID_KEY] for row in self._rows}
            merged = []
            for row in _merge(compacted, self._rows, through):
                if row[ROW_ID_KEY] in existing:
                    merged.append(freeze(row))
                else:
                    merged.append(self._timestamped(row))
            directory = os.path.dirname(self._path) or "."
            replacement = tempfile.NamedTemporaryFile(
                mode="wb",
                buffering=0,
                prefix=f".{os.path.basename(self._path)}.",
                dir=directory,
                delete=False,
            )
            try:
                for row in merged:
                    _write_row(replacement, row)
                os.fsync(replacement.fileno())
                descriptor = os.open(directory, os.O_RDONLY)
                try:
                    os.replace(replacement.name, self._path)
                    # The replacement is now visible even if directory sync
                    # fails. Future appends must go to that same file.
                    previous = self._log
                    self._log = replacement
                    self._rows = merged
                    try:
                        os.fsync(descriptor)
                    finally:
                        previous.close()
                finally:
                    os.close(descriptor)
            except OSError as error:
                if self._log is replacement:
                    message = f"journal replacement installed: {error}"
                    raise JournalFinalizeError(message) from error
                raise
            finally:
                if self._log is not replacement:
                    try:
                        replacement.close()
                    finally:
                        Path(replacement.name).unlink(missing_ok=True)
            log.info(
                "history rewritten path=%s rows=%d", self._path, len(merged)
            )
            return tuple(merged)

    def _timestamped(self, row):
        now = self._clock()
        if now.utcoffset() is None:
            message = "journal clock must return a timezone-aware datetime"
            raise ValueError(message)
        timestamp = now.astimezone(UTC).isoformat(timespec="microseconds")
        return freeze({**row, "timestamp": timestamp})

    def close(self):
        with self._lock:
            self._log.close()


def _merge(compacted, current, through):
    """Zip a compacted sequence onto the journal it was derived from.

    Row order never changes on either side, so one forward pass is
    enough. Within the prefix the caller read, a row `compacted` passes
    over is one it replaced; past that prefix every row was appended
    while the caller worked and is carried through untouched.
    """
    boundary = _boundary(current, through)
    positions = {}
    edited = set()
    for position, row in enumerate(current[:boundary]):
        positions.setdefault(row[ROW_ID_KEY], position)
        target = row.get("replacement", row).get(ROW_EDIT_KEY)
        if target is not None:
            edited.add(target)
    merged = []
    index = 0
    kept = 0
    for row in compacted:
        row_id = row[ROW_ID_KEY]
        position = positions.get(row_id)
        if position is None:
            merged.append(row)
            continue
        if position < index:
            message = f"compacted journal row {row_id} is out of order"
            raise JournalRewriteConflict(message)
        original = current[position]
        if "timestamp" in original:
            row = {**row, "timestamp": original["timestamp"]}
        elif "timestamp" in row:
            row = dict(row)
            del row["timestamp"]
        index = position + 1
        kept += 1
        if (
            row_id not in edited
            and row[ROW_ITEM_KEY] == original[ROW_ITEM_KEY]
            and "read_baselines" in original
        ):
            row = {**row, "read_baselines": original["read_baselines"]}
        elif "read_baselines" in row:
            row = dict(row)
            del row["read_baselines"]
        merged.append(row)
    merged.extend(current[boundary:])
    log.info(
        "compaction merge compacted=%d current=%d merged=%d replaced=%d "
        "tail=%d",
        len(compacted),
        len(current),
        len(merged),
        boundary - kept,
        len(current) - boundary,
    )
    return merged


def _boundary(current, through):
    """Find how far into the journal the caller had read."""
    if through is None:
        return 0
    for position, row in enumerate(current):
        if row[ROW_ID_KEY] == through:
            return position + 1
    message = f"missing boundary row {through} in current journal"
    raise JournalRewriteConflict(message)


def _write_row(stream, row):
    line = json.dumps(row, separators=(",", ":"))
    remaining = memoryview(line.encode("utf-8") + b"\n")
    while remaining:
        written = stream.write(remaining)
        if not written:
            message = "journal write made no progress"
            raise OSError(message)
        remaining = remaining[written:]


def _recover_rows(journal):
    journal.seek(0)
    rows = []
    for number, line in enumerate(journal, start=1):
        terminated = line.endswith(b"\n")
        if line.strip():
            try:
                rows.append(_row(json.loads(line.decode("utf-8")), number))
            except (ValueError, RecursionError) as error:
                if not terminated:
                    journal.truncate(journal.tell() - len(line))
                    log.warning(
                        "discarding torn journal tail: %s line %d: %s",
                        journal.name,
                        number,
                        error,
                    )
                else:
                    log.exception(
                        "CORRUPT JOURNAL LINE: %s line %d", journal.name, number
                    )
                continue
        if not terminated:
            journal.write(b"\n")
            journal.flush()
    return rows


def _row(value, number):
    if not isinstance(value, dict):
        message = "expected a journal record or legacy conversation item"
        raise ValueError(message)
    if ROW_ITEM_KEY not in value and ROW_EDIT_KEY not in value:
        if isinstance(value.get("role"), str) or isinstance(
            value.get("type"), str
        ):
            # A later tagged retention row can refer to this bare row.
            # Its identity must remain the same when the journal reopens.
            bare = json.dumps(value, separators=(",", ":"), sort_keys=True)
            digest = hashlib.sha256(f"{number}\n{bare}".encode()).hexdigest()
            return item_row(
                value, row_id=f"legacy-{digest}", kind=_legacy_kind(value)
            )
    elif (
        isinstance(value.get(ROW_ID_KEY), str)
        and isinstance(value.get(ROW_ITEM_KEY), dict)
        and (ROW_EDIT_KEY not in value or isinstance(value[ROW_EDIT_KEY], str))
    ):
        baselines = value.get("read_baselines", [])
        if isinstance(baselines, list) and all(
            isinstance(entry, dict) for entry in baselines
        ):
            replacement = value.get("replacement")
            if replacement is not None and not (
                value.get("kind") == "retention"
                and isinstance(replacement, dict)
                and isinstance(replacement.get(ROW_EDIT_KEY), str)
                and isinstance(replacement.get(ROW_ITEM_KEY), dict)
            ):
                message = "invalid journal retention replacement"
                raise ValueError(message)
            if "kind" not in value and ROW_EDIT_KEY not in value:
                value = {**value, "kind": _legacy_kind(value[ROW_ITEM_KEY])}
            return freeze(value)
    message = "invalid journal record"
    raise ValueError(message)


def _legacy_kind(item):
    contents = item.get("content")
    if not isinstance(contents, list):
        return "item"
    for content in contents:
        if not isinstance(content, dict):
            continue
        text = content.get("text")
        if not isinstance(text, str):
            continue
        if text.startswith(COMPACTION_SUMMARY_PREFIX):
            return "summary"
        if text.startswith('<clive retention="durable">'):
            return "retention"
    return "item"
