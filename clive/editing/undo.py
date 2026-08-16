"""Persistent, bounded reverse-edit history."""

import difflib
import hashlib
import json
import os
from pathlib import Path

type UndoRecord = tuple[Path, str | None, str | None]

DEFAULT_UNDO_HISTORY_BYTES = 10 * 1024 * 1024


class UndoUnavailable(Exception):
    pass


class UndoConflict(Exception):
    pass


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

    def remember(self, key: str, records: list[UndoRecord]) -> bool:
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

    def undo(self, key: str):
        entry = next(
            (entry for entry in self._entries if entry["key"] == key), None
        )
        if entry is None:
            message = f"no undoable changes for key {key!r}"
            raise UndoUnavailable(message)
        payload_path = self._directory / entry["file"]
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
        plans = [
            self._plan_reverse(record)
            for record in reversed(payload["records"])
        ]
        changes = []
        for path, current, desired, kind in plans:
            if desired is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(desired.encode("utf-8"))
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

    def _plan_reverse(self, record):
        path = Path(record["path"])
        before = record["before"]
        after = record["after"]
        if before is None:
            current = _read_text(path)
            if current != after:
                raise _conflict(path)
            return path, current, None, "deleted"
        if after is None:
            if path.exists():
                raise _conflict(path)
            return path, None, before, "created"
        current = _read_text(path)
        if current is None:
            raise _conflict(path)
        try:
            desired = _apply_reverse(current, _reverse_hunks(after, before))
        except ValueError as error:
            raise _conflict(path) from error
        return path, current, desired, "modified"

    def _evict_until_fits(self, incoming_size):
        retained = sum(entry["size"] for entry in self._entries)
        while self._entries and retained + incoming_size > self._max_bytes:
            oldest = self._entries.pop(0)
            (self._directory / oldest["file"]).unlink(missing_ok=True)
            retained -= oldest["size"]

    def _load_index(self):
        if not self._index_path.exists():
            return []
        return json.loads(self._index_path.read_text(encoding="utf-8"))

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


def _apply_reverse(content, hunks):
    lines = content.split("\n")
    position = 0
    for hunk in hunks:
        anchor = hunk["anchor"]
        if anchor is not None:
            anchor_index = _find_exact(lines, [anchor], position)
            if anchor_index < 0:
                raise ValueError(anchor)
            position = anchor_index + 1
        pattern = [text for kind, text in hunk["lines"] if kind != "+"]
        replacement = [text for kind, text in hunk["lines"] if kind != "-"]
        start = _find_exact(lines, pattern, position)
        if start < 0:
            raise ValueError(pattern)
        lines[start : start + len(pattern)] = replacement
        position = start + len(replacement)
    return "\n".join(lines)


def _find_exact(lines, pattern, start):
    for index in range(start, len(lines) - len(pattern) + 1):
        if lines[index : index + len(pattern)] == pattern:
            return index
    return -1


def _read_text(path):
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
