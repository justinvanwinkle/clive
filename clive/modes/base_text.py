import difflib
import logging
from pathlib import Path

from clive.constants import UNIFIED_DIFF_NULL_PATH
from clive.editing.patch import apply_update
from clive.editing.patch import parse_document
from clive.editing.patch import PatchError
from clive.editing.undo import UndoConflict
from clive.editing.undo import UndoUnavailable

log = logging.getLogger(__name__)

MAX_READ_BYTES = 200_000


class BaseTextMode:
    def __init__(self, root, undo_manager):
        self._root = Path(root)
        self._undo_manager = undo_manager
        self._served = {}

    def read(self, key, path_value):
        log.debug("file read starting key=%s path=%s", key, path_value)
        if not path_value:
            return {
                "key": key,
                "status": "error",
                "reason": "read needs a path",
            }
        path = self.resolve(path_value)
        if not path.is_file():
            return {"key": key, "status": "missing", "path": path_value}
        data = path.read_bytes()
        log.debug(
            "file read loaded key=%s path=%s bytes=%d",
            key,
            path_value,
            len(data),
        )
        if len(data) > MAX_READ_BYTES:
            return {
                "key": key,
                "status": "too_large",
                "path": path_value,
                "bytes": len(data),
                "hint": "read a region through the shell instead",
            }
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            return {
                "key": key,
                "status": "binary",
                "path": path_value,
                "bytes": len(data),
            }
        served = self._served.get(str(path))
        if served == content:
            log.debug("file read unchanged key=%s path=%s", key, path_value)
            return {"key": key, "status": "unchanged", "path": path_value}
        self._served[str(path)] = content
        if served is None:
            return {
                "key": key,
                "status": "ok",
                "path": path_value,
                "content": content,
            }
        diff = difflib.unified_diff(
            served.splitlines(keepends=True),
            content.splitlines(keepends=True),
            fromfile=f"{path_value}:as-you-last-saw-it",
            tofile=path_value,
        )
        return {
            "key": key,
            "status": "changed",
            "path": path_value,
            "diff": "".join(diff),
        }

    def patch(self, key, document, changes):
        document_bytes = (
            len(document.encode("utf-8")) if isinstance(document, str) else None
        )
        log.info(
            "file patch starting key=%s document_bytes=%s", key, document_bytes
        )
        if not isinstance(document, str):
            return {
                "key": key,
                "status": "error",
                "reason": "patch needs a document",
            }
        try:
            sections = parse_document(document)
        except PatchError as error:
            return {"key": key, "status": "malformed", "reason": str(error)}
        records = []
        files = []
        log.info("file patch parsed key=%s sections=%d", key, len(sections))
        for section in sections:
            log.debug(
                "file patch section key=%s action=%s path=%s",
                key,
                section["action"],
                section["path"],
            )
            try:
                result = self._apply_section(section, records, changes)
            except OSError as error:
                result = {
                    "path": section["path"],
                    "action": section["action"],
                    "status": "failed",
                    "reason": f"{type(error).__name__}: {error}",
                }
            files.append(result)
        undoable = bool(records) and self._undo_manager.remember(key, records)
        applied = sum(1 for file in files if file["status"] == "applied")
        if applied == len(files):
            status = "applied"
        elif applied:
            status = "partial"
        else:
            status = "failed"
        result = {
            "key": key,
            "status": status,
            "files": files,
            "undoable": undoable,
        }
        diff = "".join(file.get("diff", "") for file in files)
        if diff:
            result["diff"] = diff
        log.info(
            "file patch finished key=%s status=%s files=%d undoable=%s",
            key,
            status,
            len(files),
            undoable,
        )
        return result

    def _apply_section(self, section, records, changes):
        action = section["action"]
        path_value = section["path"]
        path = self.resolve(path_value)
        result = {"path": path_value, "action": action}
        if action == "add":
            if path.exists():
                return {
                    **result,
                    "status": "failed",
                    "reason": "file already exists",
                }
            self._write(
                path,
                section["content"],
                records,
                changes,
                before=None,
                kind="created",
            )
            diff = _unified_diff(
                None, section["content"], UNIFIED_DIFF_NULL_PATH, path_value
            )
            return {**result, "status": "applied", "diff": diff}
        before = self._read_text(path)
        if before is None:
            return {
                **result,
                "status": "failed",
                "reason": "file is missing or not utf-8 text",
            }
        if action == "delete":
            path.unlink()
            records.append((path, before, None))
            self._served.pop(str(path), None)
            changes.append({"path": str(path), "kind": "deleted"})
            diff = _unified_diff(
                before, None, path_value, UNIFIED_DIFF_NULL_PATH
            )
            return {**result, "status": "applied", "diff": diff}
        try:
            after = apply_update(before, section["hunks"])
        except PatchError as error:
            return {**result, "status": "failed", "reason": str(error)}
        move_to = section["move_to"]
        if move_to is None:
            self._write(
                path, after, records, changes, before=before, kind="modified"
            )
            diff = _unified_diff(before, after, path_value, path_value)
            return {**result, "status": "applied", "diff": diff}
        target = self.resolve(move_to)
        if target.exists():
            return {
                **result,
                "status": "failed",
                "reason": "move destination exists",
            }
        self._write(
            target, after, records, changes, before=None, kind="created"
        )
        try:
            path.unlink()
        except OSError:
            target.unlink(missing_ok=True)
            records.pop()
            changes.pop()
            self._served.pop(str(target), None)
            raise
        records.append((path, before, None))
        self._served.pop(str(path), None)
        changes.append({
            "path": str(path),
            "kind": "moved",
            "moved_to": str(target),
        })
        diff = _unified_diff(before, after, path_value, move_to)
        return {
            **result,
            "status": "applied",
            "moved_to": move_to,
            "diff": diff,
        }

    def undo(self, key, of, changes):
        log.info("file undo starting key=%s target=%s", key, of)
        try:
            reverted_changes = self._undo_manager.undo(of)
        except UndoUnavailable as error:
            log.warning("file undo unavailable key=%s target=%s", key, of)
            return {"key": key, "status": "error", "reason": str(error)}
        except UndoConflict as error:
            log.warning("file undo conflict key=%s target=%s", key, of)
            return {"key": key, "status": "conflict", "reason": str(error)}
        files = []
        for change in reverted_changes:
            path = Path(change["path"])
            if change["kind"] == "deleted":
                self._served.pop(change["path"], None)
            else:
                self._served[change["path"]] = self._read_text(path)
            changes.append({"path": change["path"], "kind": change["kind"]})
            path_value = self._display_path(path)
            fromfile = (
                UNIFIED_DIFF_NULL_PATH
                if change["before"] is None
                else path_value
            )
            tofile = (
                UNIFIED_DIFF_NULL_PATH
                if change["after"] is None
                else path_value
            )
            diff = _unified_diff(
                change["before"], change["after"], fromfile, tofile
            )
            files.append({
                "path": path_value,
                "status": "reverted",
                "diff": diff,
            })
        result = {
            "key": key,
            "status": "reverted",
            "files": files,
            "diff": "".join(file["diff"] for file in files),
        }
        log.info(
            "file undo finished key=%s target=%s files=%d", key, of, len(files)
        )
        return result

    def _write(self, path, content, records, changes, *, before, kind):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
        self._served[str(path)] = content
        records.append((path, before, content))
        changes.append({"path": str(path), "kind": kind})

    def _read_text(self, path):
        if not path.is_file():
            return None
        try:
            return path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            return None

    def resolve(self, value):
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = self._root / path
        return path.resolve()

    def _display_path(self, path):
        try:
            return str(path.relative_to(self._root))
        except ValueError:
            return str(path)


def _unified_diff(before, after, fromfile, tofile):
    before_lines = [] if before is None else before.splitlines(keepends=True)
    after_lines = [] if after is None else after.splitlines(keepends=True)
    lines = difflib.unified_diff(
        before_lines, after_lines, fromfile=fromfile, tofile=tofile
    )
    normalized = []
    for line in lines:
        if line.endswith("\n"):
            normalized.append(line)
            continue
        normalized.extend((f"{line}\n", "\\ No newline at end of file\n"))
    if not normalized and fromfile != tofile:
        return f"--- {fromfile}\n+++ {tofile}\n"
    return "".join(normalized)
