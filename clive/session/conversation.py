import logging
from typing import NamedTuple

from clive.constants import ROW_EDIT_KEY
from clive.constants import ROW_ID_KEY
from clive.constants import ROW_ITEM_KEY
from clive.read_context import ReadContext
from clive.session.journal import carried_row
from clive.session.journal import edit_row
from clive.session.journal import item_row
from clive.session.journal import JournalFinalizeError
from clive.session.journal import retention_row

log = logging.getLogger(__name__)


class WorkingEntry(NamedTuple):
    row_id: str
    item: dict
    read_baselines: tuple[dict, ...]
    kind: str


class RetentionDecision(NamedTuple):
    target_id: str
    item: dict
    replacement: dict | None


class WorkingSet:
    """Fold journal rows into the live provider context.

    This is the only place that decides what a row means. An item row
    extends the context; an edit row replaces the content of the entry it
    names, in place, and is discarded when that entry is no longer here.
    An edit only ever replaces verbatim content with a smaller summary of
    it, so a discarded edit costs nothing: whatever removed the entry
    already removed the content the edit was written to shrink.
    """

    def __init__(self):
        self._entries = []

    def apply(self, row):
        target = row.get(ROW_EDIT_KEY)
        if target is None:
            replacement = row.get("replacement")
            if replacement is not None:
                self._replace(replacement[ROW_EDIT_KEY], replacement)
            self._entries.append(
                WorkingEntry(
                    row[ROW_ID_KEY],
                    row[ROW_ITEM_KEY],
                    tuple(row.get("read_baselines", ())),
                    row["kind"],
                )
            )
            return True
        return self._replace(target, row)

    def _replace(self, target, row):
        for position, entry in enumerate(self._entries):
            if entry.row_id == target:
                self._entries[position] = WorkingEntry(
                    target, row[ROW_ITEM_KEY], (), entry.kind
                )
                return True
        log.debug("edit discarded; target is not live id=%s", target)
        return False

    def reset(self, rows):
        self._entries = []
        for row in rows:
            self.apply(row)

    def items(self):
        return tuple(entry.item for entry in self._entries)

    def row_ids(self):
        return tuple(entry.row_id for entry in self._entries)

    def entries(self):
        return tuple(self._entries)

    def read_context(self):
        return ReadContext(entry.read_baselines for entry in self._entries)

    def __len__(self):
        return len(self._entries)

    def __iter__(self):
        return iter(self.items())


def replay(rows):
    working = WorkingSet()
    working.reset(rows)
    return working


class ConversationHistory:
    """One AI's context: a journal to write and a working set to send."""

    def __init__(self, store, *, owner=None):
        self._store = store
        try:
            rows = store.rows()
            self._working = WorkingSet()
            self._working.reset(rows)
            log.info(
                "conversation loaded rows=%d items=%d",
                len(rows),
                len(self._working),
            )
            if owner is not None:
                owner.add(self)
        except BaseException:
            self.close()
            raise

    def items(self):
        return self._working.items()

    def row_ids(self):
        return self._working.row_ids()

    def __len__(self):
        return len(self._working)

    def __iter__(self):
        return iter(self._working)

    def append(self, item, *, read_baselines=(), row_id=None):
        row = item_row(item, read_baselines=read_baselines, row_id=row_id)
        self._store.append(row)
        self._working.apply(row)
        log.debug(
            "conversation item appended kind=%s role=%s total_items=%d",
            item.get("type", "message"),
            item.get("role"),
            len(self._working),
        )
        return row[ROW_ID_KEY]

    def edit(self, target_id, item):
        """Journal a replacement for one entry; report whether it landed."""
        row = edit_row(target_id, item)
        self._store.append(row)
        return self._working.apply(row)

    def find_output(self, call_id):
        """Locate the most recent tool result for `call_id`."""
        items = self._working.items()
        row_ids = self._working.row_ids()
        for position in range(len(items) - 1, -1, -1):
            item = items[position]
            if (
                item.get("type") == "function_call_output"
                and item.get("call_id") == call_id
            ):
                return row_ids[position], item
        return None, None

    def retain_output(self, decision):
        row = retention_row(
            decision.item, decision.target_id, decision.replacement
        )
        self._store.append(row)
        self._working.apply(row)

    def compaction_generation(self):
        return [
            entry.row_id
            for entry in self._working.entries()
            if entry.kind == "summary"
        ]

    def compaction_entries(self):
        return replay(self._store.rows()).entries()

    def install_summary(self, covered, summary, *, pin_retention, validate):
        rows = self._store.rows()
        entries = replay(rows).entries()
        through = rows[-1][ROW_ID_KEY] if rows else None
        retained = []
        for entry in entries:
            if entry.row_id not in covered or (
                pin_retention and entry.kind == "retention"
            ):
                retained.append(entry)
        before = tuple(entry.item for entry in entries)
        candidate = (summary, *(entry.item for entry in retained))
        outcome = validate(before, candidate)
        if "error" in outcome:
            return outcome
        compacted = [item_row(summary, kind="summary")]
        compacted.extend(
            carried_row(entry.row_id, entry.item, kind=entry.kind)
            for entry in retained
        )
        try:
            self.rewrite(compacted, through)
        except JournalFinalizeError as error:
            return {**outcome, "summary": summary, "error": str(error)}
        return {**outcome, "summary": summary}

    def snapshot(self):
        """Read the journal and everything derived from it at once.

        Compaction works from this rather than from the live working
        set, so what it plans against and the boundary it later hands
        back to `rewrite` describe the same instant.
        """
        rows = self._store.rows()
        working = replay(rows)
        through = rows[-1][ROW_ID_KEY] if rows else None
        return working.items(), working.row_ids(), through

    def rewrite(self, compacted, through):
        try:
            rows = self._store.rewrite(compacted, through)
        except JournalFinalizeError:
            self._working.reset(self._store.rows())
            raise
        self._working.reset(rows)

    def read_context(self):
        # Background reads use one journal snapshot, never the working set
        # that the session thread may currently be extending or replacing.
        return replay(self._store.rows()).read_context()

    def close(self):
        self._store.close()
