import hashlib
import json
import logging
import threading
from datetime import datetime
from datetime import UTC

from clive.constants import DEBUG_BODY_DIRECTORY
from clive.constants import DEBUG_INDEX_FILENAME
from clive.constants import DEBUG_REDACTED_HEADERS

log = logging.getLogger(__name__)

_DIGEST_LENGTH = 16


class RequestRecorder:
    """Record every outbound provider request under the session directory.

    A prompt cache only pays while one request repeats the leading bytes
    of the previous one, so each entry digests the payload chunk by chunk
    and names the first chunk that changed since the last request on the
    same transport. That names the block which truncates the reusable
    prefix, which a token count alone cannot.
    """

    def __init__(self, directory, *, record_bodies):
        self._index_path = directory / DEBUG_INDEX_FILENAME
        self._body_directory = directory / DEBUG_BODY_DIRECTORY
        self._record_bodies = record_bodies
        self._lock = threading.Lock()
        self._sequence = 0
        self._previous = {}
        directory.mkdir(parents=True, exist_ok=True)
        if record_bodies:
            self._body_directory.mkdir(parents=True, exist_ok=True)

    def record(self, *, transport, payload, headers=None):
        digests = _chunk_digests(payload)
        # One lock covers the sequence, the per-transport comparison, and
        # the append, so concurrent AIs cannot interleave a line or reuse
        # a body filename.
        with self._lock:
            self._sequence += 1
            sequence = self._sequence
            previous = self._previous.get(transport)
            self._previous[transport] = digests
            entry = {
                "sequence": sequence,
                "time": datetime.now(UTC).isoformat(),
                "transport": transport,
                "model": (
                    payload.get("model") if isinstance(payload, dict) else None
                ),
                "chunks": len(digests),
                "chars": sum(digest["chars"] for digest in digests),
                "previous_chunks": 0 if previous is None else len(previous),
                **_comparison(previous, digests),
                "breakpoints": _breakpoint_paths(payload),
                "headers": _safe_headers(headers),
                "digests": digests,
            }
            try:
                if self._record_bodies:
                    entry["body"] = self._write_body(sequence, payload)
                self._append(entry)
            except OSError:
                # Diagnostics must never end a turn that could continue.
                log.exception("request recording failed sequence=%d", sequence)
        return sequence

    def _write_body(self, sequence, payload):
        name = f"{sequence:06d}.json"
        body = json.dumps(payload, indent=2, ensure_ascii=False)
        (self._body_directory / name).write_text(body + "\n", encoding="utf-8")
        return f"{DEBUG_BODY_DIRECTORY}/{name}"

    def _append(self, entry):
        with self._index_path.open("a", encoding="utf-8") as index:
            index.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _chunk_digests(payload):
    digests = []
    for path, value in _nodes(payload):
        if not isinstance(value, dict | list):
            digests.append(_digest(path, value))
    return digests


def _nodes(value, path=()):
    # Walking in insertion order reproduces the order json.dumps writes,
    # so chunk position matches position in the serialized request.
    yield path, value
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _nodes(item, (*path, str(key)))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _nodes(item, (*path, str(index)))


def _digest(path, value):
    text = value if isinstance(value, str) else json.dumps(value)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {
        "path": "/".join(path),
        "chars": len(text),
        "sha": digest[:_DIGEST_LENGTH],
    }


def _comparison(previous, current):
    stable_chunks = stable_chars = 0
    first_change = None
    for old, new in zip(previous or (), current, strict=False):
        if old != new:
            first_change = new["path"]
            break
        stable_chunks += 1
        stable_chars += new["chars"]
    return {
        "stable_chunks": stable_chunks,
        "stable_chars": stable_chars,
        "first_change": first_change,
    }


def _breakpoint_paths(payload):
    paths = []
    for path, value in _nodes(payload):
        if isinstance(value, dict) and "cache_control" in value:
            paths.append("/".join(path))
    return paths


def _safe_headers(headers):
    if not headers:
        return {}
    safe = {}
    for name, value in headers.items():
        lowered = str(name).lower()
        if lowered in DEBUG_REDACTED_HEADERS:
            safe[lowered] = f"<redacted {len(str(value))} chars>"
        else:
            safe[lowered] = str(value)
    return safe
