import difflib
import glob
import hashlib
import logging
import tempfile
from pathlib import Path

from pygments.lexers import get_lexer_for_filename
from pygments.util import ClassNotFound

from clive.constants import COMMAND_OUTPUT_DIRECTORY
from clive.constants import OUTPUT_KIND_BINARY
from clive.constants import OUTPUT_KIND_FIELD
from clive.constants import OUTPUT_KIND_TERMINAL
from clive.constants import OUTPUT_KIND_UNKNOWN
from clive.constants import READ_OUTPUT_DIRECTORY
from clive.constants import UNIFIED_DIFF_NULL_PATH
from clive.editing.patch import apply_update
from clive.editing.patch import parse_document
from clive.editing.patch import PatchError
from clive.editing.undo import PartialUndo
from clive.editing.undo import read_editable_text
from clive.editing.undo import UndoConflict
from clive.editing.undo import UndoUnavailable
from clive.output_artifacts import claim_output_writes
from clive.output_artifacts import record_output
from clive.output_artifacts import SessionArtifacts
from clive.terminal.plain import render_terminal_output
from clive.tools.tool import safe_display_text

log = logging.getLogger(__name__)


def _unknown_kind(kind):
    return {OUTPUT_KIND_FIELD: kind} if kind == OUTPUT_KIND_UNKNOWN else {}


class BaseTextMode:
    def __init__(
        self,
        root,
        undo_manager,
        output_directory,
        opaque_directories,
        *,
        max_read_bytes,
    ):
        self._root = Path(root)
        self._undo_manager = undo_manager
        self._session_directory = Path(output_directory).resolve()
        self._artifacts = SessionArtifacts(self._session_directory)
        self._output_directory = self._session_directory / READ_OUTPUT_DIRECTORY
        self._opaque_directories = tuple(
            Path(directory).resolve() for directory in opaque_directories
        )
        self._max_read_bytes = max_read_bytes

    @property
    def root(self):
        return self._root

    def at_directory(self, directory):
        return BaseTextMode(
            directory,
            self._undo_manager,
            self._session_directory,
            self._opaque_directories,
            max_read_bytes=self._max_read_bytes,
        )

    def read(
        self,
        key,
        path_value,
        *,
        start_line=None,
        end_line=None,
        head=None,
        tail=None,
        line_numbers=False,
        strip_ansi_colors=True,
        read_context=None,
    ):
        log.debug("file read starting key=%s path=%s", key, path_value)
        error = self._validate_selection(
            key, path_value, start_line, end_line, head, tail, line_numbers
        )
        if error is not None:
            return error
        path = self.resolve(path_value)
        if path.is_dir():
            reason = (
                "read path is a directory; use glob to list files, then "
                "read specific files or a narrow glob"
            )
            return _result(key, "error", path=path_value, reason=reason)
        selection = (
            glob.has_magic(path_value)
            or start_line is not None
            or end_line is not None
            or head is not None
            or tail is not None
            or line_numbers
        )
        if selection:
            return self._read_selection(
                key,
                path_value,
                start_line=start_line,
                end_line=end_line,
                head=head,
                tail=tail,
                line_numbers=line_numbers,
                strip_ansi_colors=strip_ansi_colors,
            )
        if not path.is_file():
            return _result(key, "missing", path=path_value)
        capture = self._artifacts.capture_file(path)
        data = capture.data
        output_kind = capture.metadata.get(OUTPUT_KIND_FIELD)
        kind_details = _unknown_kind(output_kind)
        if data is not None and len(data) > self._max_read_bytes:
            return _result(
                key,
                "too_large",
                path=path_value,
                bytes=len(data),
                hint="use head, tail, or a line range to select fewer lines",
                **kind_details,
            )
        content, descriptor = self._read_content(
            path, capture, strip_ansi_colors
        )
        if descriptor is not None:
            return _result(key, "ok", **{**descriptor, "path": path_value})
        assert data is not None
        if content is None:
            return _result(key, "binary", path=path_value, bytes=len(data))
        terminal_output = output_kind == OUTPUT_KIND_TERMINAL
        view = "text"
        if terminal_output:
            view = "terminal_plain" if strip_ansi_colors else "terminal_raw"
        if read_context is None:
            baseline = None
        else:
            baseline = read_context.lookup(str(path), view)
        digest = hashlib.sha256(data).hexdigest()
        if baseline is not None and baseline.digest == digest:
            log.debug("file read unchanged key=%s path=%s", key, path_value)
            return _result(key, "unchanged", path=path_value, **kind_details)
        raw = self._raw_snapshot(data) if terminal_output else {}
        if read_context is not None:
            read_context.record(
                str(path),
                view,
                content,
                digest,
                before_digest=None if baseline is None else baseline.digest,
            )
        if baseline is None:
            return _result(
                key,
                "ok",
                path=path_value,
                content=content,
                **raw,
                **kind_details,
            )
        diff = difflib.unified_diff(
            baseline.content.splitlines(keepends=True),
            content.splitlines(keepends=True),
            fromfile=f"{path_value}:as-you-last-saw-it",
            tofile=path_value,
        )
        return _result(
            key,
            "changed",
            path=path_value,
            diff="".join(diff),
            **raw,
            **kind_details,
        )

    def _read_selection(
        self,
        key,
        path_value,
        *,
        start_line=None,
        end_line=None,
        head=None,
        tail=None,
        line_numbers=False,
        strip_ansi_colors=True,
    ):
        paths = self._selection_paths(path_value)
        if not paths:
            return _result(key, "missing", path=path_value)
        sections = []
        display_sections = []
        context_files = []
        raw_paths = []
        selected_bytes = 0
        skipped_binary = 0
        for path in paths:
            capture = self._artifacts.capture_file(path)
            output_kind = capture.metadata.get(OUTPUT_KIND_FIELD)
            kind_details = _unknown_kind(output_kind)
            content, descriptor = self._read_content(
                path, capture, strip_ansi_colors
            )
            if descriptor is not None:
                sections.append(_descriptor_section(descriptor))
                display_sections.append(_display_descriptor_section(descriptor))
                context_files.append({
                    "path": descriptor["path"],
                    **kind_details,
                })
                continue
            if content is None:
                skipped_binary += 1
                continue
            terminal_output = output_kind == OUTPUT_KIND_TERMINAL
            if terminal_output and not strip_ansi_colors:
                lines = content.split("\n")
                if lines and not lines[-1]:
                    lines.pop()
            else:
                lines = content.splitlines()
            first = 1 if start_line is None else start_line
            last = len(lines) if end_line is None else min(end_line, len(lines))
            if head is not None:
                last = min(head, len(lines))
            elif tail is not None:
                first = max(1, len(lines) - tail + 1)
            chosen = lines[first - 1 : last]
            rendered = _number_lines(chosen, first) if line_numbers else chosen
            body = "\n".join(rendered)
            selected_bytes += len(body.encode())
            if selected_bytes > self._max_read_bytes:
                return _result(
                    key,
                    "too_large",
                    path=path_value,
                    bytes=selected_bytes,
                    hint="narrow the glob or select fewer lines",
                )
            label = self._display_path(path)
            context_file = {
                "path": label,
                "start_line": first,
                "end_line": last,
                **kind_details,
            }
            context_files.append(context_file)
            if any(
                value is not None
                for value in (start_line, end_line, head, tail)
            ):
                label = f"{label} — lines {first}-{last}"
            language = _fence_language(path)
            heading = f"## {label}\n"
            display_label = safe_display_text(label, "path omitted")
            display_heading = f"## {display_label}\n"
            if kind_details:
                heading += "\n- **output_kind:** unknown\n"
                display_heading += "\n- **output_kind:** unknown\n"
            section = f"{heading}\n```{language}\n{body}\n```\n"
            sections.append(section)
            if terminal_output:
                data = capture.data
                assert data is not None
                raw_paths.extend(self._raw_snapshot(data)["raw_output_paths"])
            display_sections.append(display_heading)
        if not sections:
            return _result(
                key,
                "binary",
                path=path_value,
                file_count=0,
                skipped_binary=skipped_binary,
            )
        markdown = "# fs.read\n\n" + "\n".join(sections)
        self._output_directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="read_",
            suffix=".md",
            dir=self._output_directory,
            delete=False,
        ) as output:
            output.write(markdown)
        result = _result(
            key,
            "ok",
            path=path_value,
            file_count=len(sections),
            skipped_binary=skipped_binary,
            content=markdown,
            content_format="markdown",
            output_path=output.name,
            context_files=context_files,
        )
        if context_files and all(
            item.get(OUTPUT_KIND_FIELD) == OUTPUT_KIND_UNKNOWN
            for item in context_files
        ):
            result[OUTPUT_KIND_FIELD] = OUTPUT_KIND_UNKNOWN
        if raw_paths:
            result["raw_output_paths"] = raw_paths
            display = "# fs.read\n\n" + "\n".join(display_sections)
            result["display_content"] = display
        return result

    def instruction_paths(
        self, action, *, document=None, undo_key=None, path=None
    ):
        if action == "patch":
            if not isinstance(document, str):
                return ()
            sections = parse_document(document)
            paths = []
            for section in sections:
                for field in ("path", "move_to"):
                    if section.get(field):
                        paths.append(self.resolve(section[field]))
            return tuple(paths)
        if action == "undo":
            return self._undo_manager.paths(undo_key)
        value = path
        if action not in {"read", "diagnostics"} or not isinstance(value, str):
            return ()
        if action == "read" and glob.has_magic(value):
            return tuple(self._selection_paths(value))
        return (self.resolve(value),)

    def _claim_writes(self, paths):
        return claim_output_writes(self._artifacts.edit_paths(paths))

    def _binary_descriptor(self, path, capture):
        return {
            "path": self._display_path(path),
            **capture.metadata,
            "bytes": capture.size,
            "hint": "Use an appropriate binary or image tool with this file.",
        }

    def _unknown_descriptor(self, path, *, data=None, captured=False):
        descriptor = {
            "path": self._display_path(path),
            OUTPUT_KIND_FIELD: OUTPUT_KIND_UNKNOWN,
            "bytes": path.stat().st_size if data is None else len(data),
            "hint": "Origin is unknown. Original bytes remain at this path.",
        }
        if captured:
            snapshot = record_output(
                self._session_directory, data, kind=OUTPUT_KIND_BINARY
            )
            descriptor["snapshot_path"] = snapshot["output_path"]
            descriptor["hint"] = (
                "Origin changed during the read. Captured bytes are in the "
                "binary snapshot."
            )
        return descriptor

    def _read_content(self, path, capture, strip):
        kind = capture.metadata.get(OUTPUT_KIND_FIELD)
        if kind == OUTPUT_KIND_BINARY:
            return None, self._binary_descriptor(path, capture)
        data = capture.data
        assert data is not None
        if kind == OUTPUT_KIND_TERMINAL:
            content = data.decode("utf-8", errors="replace")
            if strip and any(
                c in content for c in ("\x1b", "\x9b", "\r", "\b")
            ):
                content = render_terminal_output(content)
            return content, None
        try:
            return data.decode("utf-8"), None
        except UnicodeDecodeError:
            if kind == OUTPUT_KIND_UNKNOWN:
                return None, self._unknown_descriptor(
                    path, data=data, captured=capture.changed
                )
            return None, None

    def _raw_snapshot(self, data):
        # Replay must preserve the bytes read even if a live artifact grows.
        snapshot = record_output(
            self._session_directory, data, kind=OUTPUT_KIND_TERMINAL
        )
        return {"raw_output_paths": [snapshot["output_path"]]}

    def _validate_selection(
        self, key, path_value, start_line, end_line, head, tail, line_numbers
    ):
        if not isinstance(path_value, str) or not path_value:
            return _result(key, "error", reason="read needs a path")
        if not isinstance(line_numbers, bool):
            return _result(
                key, "error", reason="line_numbers must be a boolean"
            )
        fields = (
            ("start_line", start_line),
            ("end_line", end_line),
            ("head", head),
            ("tail", tail),
        )
        for name, value in fields:
            if value is not None and (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < 1
            ):
                reason = f"{name} must be a positive integer"
                return _result(key, "error", reason=reason)
        if head is not None and tail is not None:
            return _result(key, "error", reason="head and tail are exclusive")
        if (head is not None or tail is not None) and (
            start_line is not None or end_line is not None
        ):
            reason = (
                "head or tail cannot be combined with start_line or end_line"
            )
            return _result(key, "error", reason=reason)
        if (
            start_line is not None
            and end_line is not None
            and end_line < start_line
        ):
            reason = "end_line must not precede start_line"
            return _result(key, "error", reason=reason)
        return None

    def _selection_paths(self, path_value):
        pattern = self._absolute(path_value)
        matches = (
            Path(value) for value in glob.iglob(str(pattern), recursive=True)
        )
        paths = []
        output_directory = self._output_directory.resolve()
        for match in matches:
            if not match.is_file():
                continue
            resolved = match.resolve()
            excluded = (output_directory, *self._opaque_directories)
            if any(
                directory in (resolved, *resolved.parents)
                for directory in excluded
            ):
                continue
            paths.append(resolved)
        return sorted(set(paths))

    def patch(self, key, document, changes):
        if not isinstance(document, str):
            return _result(key, "error", reason="patch needs a document")
        try:
            sections = parse_document(document)
        except PatchError as error:
            return _result(key, "malformed", reason=str(error))
        records = []
        files = []
        for section in sections:
            path = section["path"]
            move_to = section.get("move_to")
            targets = (path,) if move_to is None else (path, move_to)
            try:
                with self._claim_writes(map(self._absolute, targets)):
                    result = self._apply_section(section, records, changes)
            except (OSError, ValueError) as error:
                reason = f"{type(error).__name__}: {error}"
                result = _failed_edit(path, section["action"], reason)
            files.append(result)
        return self._finish_edits(key, files, records)

    def replace_files(self, key, edits, changes):
        try:
            with self._claim_writes(edit.path for edit in edits):
                for edit in edits:
                    if read_editable_text(edit.path) != edit.before:
                        reason = f"file changed since LSP proposal: {edit.path}"
                        return _result(key, "conflict", reason=reason)
                records = []
                files = [
                    self._apply_replacement(edit, records, changes)
                    for edit in edits
                ]
                return self._finish_edits(key, files, records)
        except ValueError as error:
            return _result(key, "conflict", reason=str(error))
        except OSError as error:
            return _result(key, "error", reason=str(error))

    def _apply_replacement(self, edit, records, changes):
        label = str(edit.path)
        try:
            path = edit.path.resolve()
            # External writers need not honor Clive's artifact claims.
            if read_editable_text(path) != edit.before:
                reason = f"file changed since LSP proposal: {path}"
                return _failed_edit(label, "update", reason)
            return self._write_update(
                edit.path,
                path,
                label,
                edit.before,
                edit.after,
                records,
                changes,
            )
        except (OSError, ValueError) as error:
            return _failed_edit(
                label, "update", f"{type(error).__name__}: {error}"
            )

    def _finish_edits(self, key, files, records):
        undoable = bool(records) and self._undo_manager.remember(key, records)
        applied = sum(1 for file in files if file["status"] == "applied")
        if applied == len(files):
            status = "applied"
        elif applied:
            status = "partial"
        else:
            status = "failed"
        result = _result(key, status, files=files, undoable=undoable)
        diff = "".join(file.get("diff", "") for file in files)
        if diff:
            result["diff"] = diff
        return result

    def _apply_section(self, section, records, changes):
        action = section["action"]
        path_value = section["path"]
        requested = self._absolute(path_value)
        path = requested.resolve()
        result = {"path": path_value, "action": action}

        def failed(reason):
            return {**result, "status": "failed", "reason": reason}

        if any(
            self._artifacts.is_provenance_path(candidate)
            for candidate in (requested, path)
        ):
            return failed("cannot edit output provenance metadata")

        if action == "add":
            if path.exists():
                return failed("file already exists")
            self._artifacts.invalidate_edits((requested, path))
            self._write(
                path,
                section["content"],
                records,
                changes,
                before=None,
                kind="created",
            )
            diff = unified_diff(
                None, section["content"], UNIFIED_DIFF_NULL_PATH, path_value
            )
            return {**result, "status": "applied", "diff": diff}
        before = read_editable_text(path)
        if before is None:
            return failed("file is missing or not utf-8 text")
        if action == "delete":
            self._artifacts.invalidate_edits((requested, path))
            path.unlink()
            records.append((path, before, None))
            changes.append({"path": str(path), "kind": "deleted"})
            diff = unified_diff(
                before, None, path_value, UNIFIED_DIFF_NULL_PATH
            )
            return {**result, "status": "applied", "diff": diff}
        try:
            after = apply_update(before, section["hunks"])
        except PatchError as error:
            return failed(str(error))
        move_to = section.get("move_to")
        if move_to is None:
            return self._write_update(
                requested, path, path_value, before, after, records, changes
            )
        requested_target = self._absolute(move_to)
        target = requested_target.resolve()
        if any(
            self._artifacts.is_provenance_path(candidate)
            for candidate in (requested_target, target)
        ):
            return failed("cannot edit output provenance metadata")
        if target.exists():
            return failed("move destination exists")
        self._artifacts.invalidate_edits((
            requested,
            path,
            requested_target,
            target,
        ))
        self._write(
            target, after, records, changes, before=None, kind="created"
        )
        try:
            path.unlink()
        except OSError:
            target.unlink(missing_ok=True)
            records.pop()
            changes.pop()
            raise
        records.append((path, before, None))
        changes.append({
            "path": str(path),
            "kind": "moved",
            "moved_to": str(target),
        })
        diff = unified_diff(before, after, path_value, move_to)
        return {
            **result,
            "status": "applied",
            "moved_to": move_to,
            "diff": diff,
        }

    def _write_update(
        self, requested, path, label, before, after, records, changes
    ):
        self._artifacts.invalidate_edits((requested, path))
        self._write(
            path, after, records, changes, before=before, kind="modified"
        )
        return {
            "path": label,
            "action": "update",
            "status": "applied",
            "diff": unified_diff(before, after, label, label),
        }

    def undo(self, key, of, changes):
        log.info("file undo starting key=%s target=%s", key, of)
        failure = None
        try:
            reverted_changes = self._undo_manager.undo(
                of,
                claim_writes=self._claim_writes,
                prepare_write=self._artifacts.invalidate_edits,
            )
        except UndoUnavailable as error:
            log.warning("file undo unavailable key=%s target=%s", key, of)
            return _result(key, "error", reason=str(error))
        except UndoConflict as error:
            log.warning("file undo conflict key=%s target=%s", key, of)
            return _result(key, "conflict", reason=str(error))
        except PartialUndo as error:
            reverted_changes = error.changes
            failure = str(error)
        except (OSError, ValueError) as error:
            return _result(key, "error", reason=str(error))
        files = []
        for change in reverted_changes:
            path = Path(change["path"])
            changes.append({"path": change["path"], "kind": change["kind"]})
            path_value = self._display_path(path)
            before, after = change["before"], change["after"]
            fromfile = UNIFIED_DIFF_NULL_PATH if before is None else path_value
            tofile = UNIFIED_DIFF_NULL_PATH if after is None else path_value
            diff = unified_diff(before, after, fromfile, tofile)
            files.append({
                "path": path_value,
                "status": "reverted",
                "diff": diff,
            })
        diff = "".join(file["diff"] for file in files)
        if failure is not None:
            return _result(key, "error", reason=failure, files=files, diff=diff)
        result = _result(key, "reverted", files=files, diff=diff)
        log.info(
            "file undo finished key=%s target=%s files=%d", key, of, len(files)
        )
        return result

    def _write(self, path, content, records, changes, *, before, kind):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
        records.append((path, before, content))
        changes.append({"path": str(path), "kind": kind})

    def resolve(self, value):
        return self._absolute(value).resolve()

    def _absolute(self, value):
        """Anchor a relative path at the session or the working directory."""
        path = Path(value).expanduser()
        if path.is_absolute():
            return path
        if path.parts[:1] == (COMMAND_OUTPUT_DIRECTORY,):
            return self._session_directory / path
        return self._root / path

    def _display_path(self, path):
        for base in (self._root, self._session_directory):
            if path.is_relative_to(base):
                return str(path.relative_to(base))
        return str(path)


def _result(key, status, **fields):
    return {"key": key, "status": status, **fields}


def _failed_edit(path, action, reason):
    return {
        "path": path,
        "action": action,
        "status": "failed",
        "reason": reason,
    }


def _descriptor_section(descriptor):
    fields = "\n".join(
        f"- **{name}:** {value}"
        for name, value in descriptor.items()
        if name != "path"
    )
    return f"## {descriptor['path']}\n\n{fields}\n"


def _display_descriptor_section(descriptor):
    display = {}
    for name, value in descriptor.items():
        if isinstance(value, str):
            value = safe_display_text(value, "details omitted")
        display[name] = value
    return _descriptor_section(display)


def unified_diff(before, after, fromfile, tofile):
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


def _number_lines(lines, first):
    last = first + len(lines) - 1
    width = len(str(max(first, last)))
    return [
        f"{number:>{width}} | {line}"
        for number, line in enumerate(lines, first)
    ]


def _fence_language(path):
    try:
        lexer = get_lexer_for_filename(path.name)
    except ClassNotFound:
        return "text"
    return lexer.aliases[0] if lexer.aliases else "text"
