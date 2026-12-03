import difflib
import hashlib
import json
import os
from pathlib import Path

from clive.constants import DEFAULT_UNDO_HISTORY_BYTES
from clive.editing.patch import apply_update
from clive.editing.patch import PatchError


class UndoUnavailable(Exception):
    pass


class UndoConflict(Exception):
    pass


class PartialUndo(OSError):
    def __init__(self, error, changes):
        super().__init__(str(error))
        self.changes = changes


class UndoManager:
    """Store and apply bounded undo history for one plugin."""

    def __init__(self, directory, *, max_bytes=DEFAULT_UNDO_HISTORY_BYTES):
        if max_bytes < 0:
            message = "undo history size cannot be negative"
            raise ValueError(message)
        self._directory = Path(directory)
        self._directory.mkdir(parents=True, exist_ok=True)
        self._max_bytes = max_bytes
        self._index_path = self._directory / "index.json"
        self._entries = self._load_index()

    def keys(self):
        return frozenset(entry["key"] for entry in self._entries)

    def remember(self, key, records):
        if any(entry["key"] == key for entry in self._entries):
            message = f"undo key {key!r} is already retained"
            raise ValueError(message)
        payload = {
            "key": key,
            "records": [
                {"path": str(path), "before": before, "after": after}
                for path, before, after in records
            ],
        }
        encoded = _encode_json(payload)
        size = len(encoded)
        if size > self._max_bytes:
            return False
        self._evict_until_fits(size)
        filename = f"{hashlib.sha256(key.encode()).hexdigest()}.json"
        _write_bytes(self._directory / filename, encoded)
        self._entries.append({"key": key, "file": filename, "size": size})
        self._write_index()
        return True

    def undo(self, key, *, claim_writes, prepare_write):
        entry, payload = self._payload(key)
        records = payload["records"]
        with claim_writes(Path(record["path"]) for record in records):
            return self._reverse(entry, records, prepare_write)

    def _reverse(self, entry, records, prepare_write):
        payload_path = self._directory / entry["file"]
        plans = []
        states = {}
        for record in reversed(records):
            path = Path(record["path"])
            if path not in states:
                states[path] = (read_editable_text(path), path.exists())
            current, exists = states[path]
            plan = self._plan_reverse(record, current, exists)
            plans.append(plan)
            desired = plan[2]
            states[path] = (desired, desired is not None)
        prepare_write(tuple(path for path, _, _, _ in plans))
        changes = []
        for path, current, desired, kind in plans:
            try:
                if desired is None:
                    path.unlink()
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(desired.encode("utf-8"))
            except OSError as error:
                if not changes:
                    raise
                # Plans run in reverse record order. Keep only the prefix
                # that still needs undoing, including the failed write.
                pending = records[: -len(changes)]
                payload = _encode_json({
                    "key": entry["key"],
                    "records": pending,
                })
                _write_bytes(payload_path, payload)
                entry["size"] = len(payload)
                self._write_index()
                raise PartialUndo(error, changes) from error
            changes.append({
                "path": str(path),
                "kind": kind,
                "before": current,
                "after": desired,
            })
        payload_path.unlink()
        self._entries.remove(entry)
        self._write_index()
        return changes

    def paths(self, key):
        _, payload = self._payload(key)
        return tuple(Path(record["path"]) for record in payload["records"])

    def _payload(self, key):
        entry = next(
            (entry for entry in self._entries if entry["key"] == key), None
        )
        if entry is None:
            message = f"no undoable changes for key {key!r}"
            raise UndoUnavailable(message)
        payload_path = self._directory / entry["file"]
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
        return entry, payload

    def _plan_reverse(self, record, current, exists):
        path = Path(record["path"])
        before = record["before"]
        after = record["after"]
        if before is None:
            if current != after:
                raise _conflict(path)
            return path, current, None, "deleted"
        if after is None:
            if exists:
                raise _conflict(path)
            return path, None, before, "created"
        if current is None:
            raise _conflict(path)
        if current == after:
            return path, current, before, "modified"
        try:
            desired = apply_update(
                current, _reverse_hunks(after, before), exact=True
            )
        except PatchError as error:
            raise _conflict(path) from error
        return path, current, desired, "modified"

    def _evict_until_fits(self, incoming_size):
        retained = sum(entry["size"] for entry in self._entries)
        while self._entries and retained + incoming_size > self._max_bytes:
            oldest = self._entries.pop(0)
            (self._directory / oldest["file"]).unlink(missing_ok=True)
            retained -= oldest["size"]

    def _load_index(self):
        try:
            return json.loads(self._index_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []

    def _write_index(self):
        _write_bytes(self._index_path, _encode_json(self._entries))


def _reverse_hunks(after, before):
    after_lines = after.split("\n")
    before_lines = before.split("\n")
    matcher = difflib.SequenceMatcher(None, after_lines, before_lines)
    hunks = []
    for (
        operation,
        after_start,
        after_end,
        before_start,
        before_end,
    ) in matcher.get_opcodes():
        if operation == "equal":
            continue
        removed = after_lines[after_start:after_end]
        added = before_lines[before_start:before_end]
        anchor = after_lines[after_start - 1] if after_start else None
        lines = [("-", line) for line in removed]
        lines.extend(("+", line) for line in added)
        if not removed and anchor is None:
            lines.append((" ", after_lines[after_start]))
        hunks.append({"anchor": anchor, "lines": lines})
    return hunks


def read_editable_text(path):
    if not path.is_file():
        return None
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return None


def _conflict(path):
    message = f"cannot undo because {path} changed in the edited area"
    return UndoConflict(message)


def _encode_json(value):
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


def _write_bytes(path, content):
    temporary = path.with_suffix(f"{path.suffix}.tmp")
    temporary.write_bytes(content)
    os.replace(temporary, path)
