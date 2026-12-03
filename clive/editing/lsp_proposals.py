import json
import os
import re
import threading
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote
from urllib.parse import urlsplit
from uuid import uuid4

from clive.editing.undo import read_editable_text
from clive.lsp_documents import code_units
from clive.lsp_documents import read_position
from clive.modes.base_text import unified_diff

_PROPOSAL_ID = re.compile(r"[0-9a-f]{32}\Z")
_BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")
_LINE_END = re.compile(r"\r\n|\r|\n")


class FileEdit(NamedTuple):
    path: Path
    before: str
    after: str
    version: int | None

    @property
    def snapshot_basis(self):
        return "capture" if self.version is None else "request"

    def as_document(self):
        return {
            "path": str(self.path),
            "before": self.before,
            "after": self.after,
            "version": self.version,
            "snapshot_basis": self.snapshot_basis,
        }


class StoredProposal(NamedTuple):
    proposal_id: str
    server: str
    source_path: Path
    position_encoding: str
    records: tuple[FileEdit, ...]
    applied_key: str | None

    def as_document(self):
        return {
            "proposal_id": self.proposal_id,
            "server": self.server,
            "source_path": str(self.source_path),
            "position_encoding": self.position_encoding,
            "records": [record.as_document() for record in self.records],
            "applied_key": self.applied_key,
        }

    def encoded(self):
        return json.dumps(self.as_document(), ensure_ascii=False).encode(
            "utf-8"
        )


class LspEditProposals:
    def __init__(self, directory):
        self._directory = Path(directory)
        self._lock = threading.Lock()

    def capture(
        self, edit, *, source_path, server, position_encoding, documents=None
    ):
        documents = {} if documents is None else documents
        targets, annotations = _targets(edit, source_path)
        records = []
        seen = set()
        for path, edits, version in targets:
            path = _safe_path(path)
            if path in seen:
                message = f"duplicate edited document: {path}"
                raise ValueError(message)
            seen.add(path)
            document = documents.get(path.as_uri())
            if version is not None and (
                document is None or document.version != version
            ):
                message = (
                    f"LSP document version is unavailable or stale: {path}"
                )
                raise ValueError(message)
            current = read_editable_text(path)
            if current is None:
                message = f"edited file is missing or not UTF-8 text: {path}"
                raise ValueError(message)
            before = current if document is None else document.text
            if before != current:
                message = f"edited document changed during LSP request: {path}"
                raise ValueError(message)
            after = _apply_edits(before, edits, position_encoding, annotations)
            if before != after:
                source_version = None if document is None else document.version
                records.append(FileEdit(path, before, after, source_version))
        records.sort(key=lambda record: str(record.path))
        preview = "".join(
            unified_diff(
                record.before, record.after, str(record.path), str(record.path)
            )
            for record in records
        )
        proposal_id = uuid4().hex
        proposal = StoredProposal(
            proposal_id,
            server,
            Path(source_path),
            position_encoding,
            tuple(records),
            None,
        )
        encoded = proposal.encoded()
        # Artifacts survive resume; this owner never writes target files.
        with self._lock:
            self._directory.mkdir(parents=True, exist_ok=True)
            with self._path(proposal_id).open("xb") as stream:
                stream.write(encoded)
        return {
            "proposal_id": proposal_id,
            "server": server,
            "position_encoding": position_encoding,
            "preview": preview,
            "files": [str(record.path) for record in records],
            "document_versions": {
                str(record.path): record.version for record in records
            },
            "snapshot_basis": {
                str(record.path): record.snapshot_basis for record in records
            },
        }

    def application_records(self, proposal_id):
        with self._lock:
            return self._pending_proposal(proposal_id).records

    def apply(self, proposal_id, key, target, changes):
        with self._lock:
            proposal = self._pending_proposal(proposal_id)
            result = target.replace_files(key, proposal.records, changes)
            if result["status"] in {"applied", "partial"}:
                self._save_application(proposal, key)
            return result

    def _pending_proposal(self, proposal_id):
        if not _PROPOSAL_ID.fullmatch(proposal_id):
            message = "invalid LSP proposal ID"
            raise ValueError(message)
        proposal = self._load(proposal_id)
        if proposal.applied_key is not None:
            message = f"LSP proposal already consumed by {proposal.applied_key}"
            raise ValueError(message)
        if not proposal.records:
            message = "LSP proposal contains no changes"
            raise ValueError(message)
        return proposal

    def _save_application(self, proposal, key):
        applied = proposal._replace(applied_key=key)
        temporary = self._directory / f".{uuid4().hex}.tmp"
        try:
            with temporary.open("xb") as stream:
                stream.write(applied.encoded())
            os.replace(temporary, self._path(proposal.proposal_id))
        finally:
            temporary.unlink(missing_ok=True)

    def _load(self, proposal_id):
        try:
            document = json.loads(
                self._path(proposal_id).read_text(encoding="utf-8")
            )
        except FileNotFoundError as error:
            message = f"unknown LSP proposal: {proposal_id}"
            raise ValueError(message) from error
        records = tuple(
            FileEdit(
                Path(record["path"]),
                record["before"],
                record["after"],
                record["version"],
            )
            for record in document["records"]
        )
        document.update(
            proposal_id=proposal_id,
            source_path=Path(document["source_path"]),
            records=records,
        )
        return StoredProposal(**document)

    def _path(self, proposal_id):
        return self._directory / f"{proposal_id}.json"


def _targets(edit, source_path):
    if isinstance(edit, list):
        return [(Path(source_path), edit, None)], {}
    annotations = edit.get("changeAnnotations", {})
    if "changes" in edit and "documentChanges" in edit:
        message = "ambiguous WorkspaceEdit contains both change representations"
        raise ValueError(message)
    if "changes" in edit:
        return [
            (_uri_path(uri), edits, None)
            for uri, edits in edit["changes"].items()
        ], annotations
    changes = edit.get("documentChanges", [])
    targets = []
    for change in changes:
        if "kind" in change:
            message = "LSP resource operations are not supported"
            raise ValueError(message)
        document = change["textDocument"]
        targets.append((
            _uri_path(document["uri"]),
            change["edits"],
            document.get("version"),
        ))
    return targets, annotations


def _uri_path(uri):
    if any(char in uri for char in "\r\n\t?#"):
        message = "LSP file URI cannot contain query, fragment, or controls"
        raise ValueError(message)
    parsed = urlsplit(uri)
    if (
        parsed.scheme != "file"
        or parsed.netloc.lower() not in {"", "localhost"}
        or parsed.query
        or parsed.fragment
        or _BAD_ESCAPE.search(parsed.path)
    ):
        message = "LSP edit requires a local file URI without query or fragment"
        raise ValueError(message)
    path = Path(unquote(parsed.path, errors="strict"))
    if not path.is_absolute():
        message = "LSP file URI must be absolute"
        raise ValueError(message)
    return path


def _safe_path(path):
    path = path.resolve()
    value = str(path)
    if value != value.strip() or any(char in value for char in "\r\n\0"):
        message = "LSP target path cannot be represented safely in a patch"
        raise ValueError(message)
    return path


def _apply_edits(text, edits, encoding, annotations):
    lines = []
    start = 0
    for match in _LINE_END.finditer(text):
        lines.append((start, match.start()))
        start = match.end()
    lines.append((start, len(text)))
    replacements = []
    for index, edit in enumerate(edits):
        replacement = edit["newText"]
        annotation_id = edit.get("annotationId")
        if annotation_id is not None:
            annotation = annotations[annotation_id]
            if annotation.get("needsConfirmation", False) is not False:
                message = "LSP edit requires explicit annotation confirmation"
                raise ValueError(message)
        bounds = edit["range"]
        start = _offset(text, lines, read_position(bounds["start"]), encoding)
        end = _offset(text, lines, read_position(bounds["end"]), encoding)
        if end < start:
            message = "LSP edit range ends before its start"
            raise ValueError(message)
        replacements.append((start, end, index, replacement))
    result = []
    cursor = 0
    for start, end, _index, replacement in sorted(replacements):
        if start < cursor:
            message = "overlapping LSP edits cannot be applied"
            raise ValueError(message)
        result.extend((text[cursor:start], replacement))
        cursor = end
    result.append(text[cursor:])
    return "".join(result)


def _offset(text, lines, position, encoding):
    line, units = position.line, position.character
    start, end = lines[line]
    consumed = 0
    for index in range(start, end):
        if consumed == units:
            return index
        consumed += code_units(text[index], encoding)
        if consumed > units:
            message = "LSP range splits a Unicode character"
            raise ValueError(message)
    if consumed == units:
        return end
    message = "LSP range character is outside the document line"
    raise ValueError(message)
