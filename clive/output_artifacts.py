import codecs
import errno
import fcntl
import io
import json
import os
import re
import stat
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from clive.constants import COMMAND_OUTPUT_DIRECTORY
from clive.constants import OUTPUT_FILENAME_MAX_CHARS
from clive.constants import OUTPUT_INVALIDATION_SUFFIX
from clive.constants import OUTPUT_KIND_BINARY
from clive.constants import OUTPUT_KIND_FIELD
from clive.constants import OUTPUT_KIND_TERMINAL
from clive.constants import OUTPUT_KIND_TEXT
from clive.constants import OUTPUT_KIND_UNKNOWN
from clive.constants import OUTPUT_KINDS
from clive.constants import OUTPUT_METADATA_SUFFIX
from clive.constants import OUTPUT_WRITE_LOCK_SUFFIX
from clive.constants import SUBAGENT_DIRECTORY
from clive.directory_leases import session_root
from clive.ids import random_id
from clive.ids import session_id


def new_output_path(directory, filename="output.log"):
    """Claim an unused output log in the session's artifact directory."""
    output_directory = Path(directory) / COMMAND_OUTPUT_DIRECTORY
    if not filename or Path(filename).name != filename:
        message = "output filename must be a basename"
        raise ValueError(message)
    output_directory.mkdir(parents=True, exist_ok=True)
    while True:
        output_id = random_id()
        output_path = output_directory / f"{output_id}_{filename}"
        try:
            descriptor = os.open(
                output_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
            )
            os.close(descriptor)
        except FileExistsError:
            continue
        return output_path


def existing_output_path(session_directory, artifact_path):
    """Return the claimed path if it identifies an existing session file."""
    if artifact_path is None:
        return None
    path = Path(artifact_path)
    output_directory = (
        Path(session_directory) / COMMAND_OUTPUT_DIRECTORY
    ).resolve()
    try:
        if path.resolve().parent != output_directory or not path.is_file():
            return None
    except OSError:
        return None
    return path


def resolve_output_reference(base_directory, path):
    """Resolve a transcript path without leaving its session."""
    if base_directory is None or not isinstance(path, str) or not path:
        return None
    candidate = Path(path)
    if candidate.is_absolute():
        return None
    base = Path(base_directory).resolve()
    resolved = (base / candidate).resolve()
    return resolved if resolved.is_relative_to(base) else None


class ArtifactCapture:
    def __init__(self, metadata, data, size, *, changed=False, more=False):
        self.metadata = metadata
        self.data = data
        self.size = size
        self.changed = changed
        self.more = more


def capture_output(path, *, kinds=None, prefix=None, tail=None):
    """Capture bytes and the provenance that is still valid for those bytes."""
    before = path.stat()
    metadata = read_output_metadata(path)
    kind = metadata[OUTPUT_KIND_FIELD]
    if kinds is not None and kind not in kinds:
        return ArtifactCapture(metadata, None, before.st_size)

    more = False
    if prefix is None and tail is None:
        data = path.read_bytes()
    elif tail is not None:
        with path.open("rb") as source:
            available = os.fstat(source.fileno()).st_size
            source.seek(max(0, available - tail))
            data = source.read(tail)
    else:
        assert prefix is not None
        with path.open("rb") as source:
            available = os.fstat(source.fileno()).st_size
            data = source.read(min(prefix + 1, available))
        more = len(data) > prefix
        data = data[:prefix]

    try:
        current = read_output_metadata(path)
        after = path.stat()
        same_file = os.path.samestat(before, after)
        unchanged = kind != OUTPUT_KIND_TEXT or (
            before.st_size,
            before.st_mtime_ns,
        ) == (after.st_size, after.st_mtime_ns)
    except OSError, ValueError:
        current = None
        same_file = unchanged = False
    changed = current != metadata or not same_file or not unchanged
    if changed:
        metadata = {OUTPUT_KIND_FIELD: OUTPUT_KIND_UNKNOWN}
    return ArtifactCapture(
        metadata, data, len(data), changed=changed, more=more
    )


class SessionArtifacts:
    def __init__(self, directory):
        self._root = session_root(Path(directory).resolve())

    def capture_file(self, path):
        if not self._owns(path):
            data = path.read_bytes()
            return ArtifactCapture({}, data, len(data))
        return capture_output(
            path,
            kinds=(OUTPUT_KIND_TERMINAL, OUTPUT_KIND_TEXT, OUTPUT_KIND_UNKNOWN),
        )

    def is_provenance_path(self, path):
        return self._owns(path) and is_output_provenance_path(path)

    def edit_paths(self, paths):
        candidates = []
        for value in paths:
            path = Path(value)
            resolved = path.resolve()
            owned = self._owns(path)
            target_owned = self._owns(resolved)
            if path.is_symlink() and owned and not target_owned:
                message = f"output artifact symlink leaves its owner: {path}"
                raise ValueError(message)
            aliases = ((path, owned), (resolved, target_owned))
            for candidate, is_owned in aliases:
                if not is_owned:
                    continue
                if is_output_provenance_path(candidate):
                    message = f"cannot edit output provenance: {candidate}"
                    raise ValueError(message)
                if candidate not in candidates:
                    candidates.append(candidate)
        return tuple(candidates)

    def invalidate_edits(self, paths):
        for path in self.edit_paths(paths):
            invalidate_output_provenance(path)

    def _owns(self, path):
        candidate = path.parent.resolve() / path.name
        for owner in candidate.parents:
            if owner != self._root and session_id(owner.name) is None:
                continue
            parts = candidate.relative_to(owner).parts
            position = 0
            while (
                position + 2 < len(parts)
                and parts[position] == SUBAGENT_DIRECTORY
            ):
                position += 2
            if (
                position + 1 < len(parts)
                and parts[position] == COMMAND_OUTPUT_DIRECTORY
            ):
                return True
        return False


class OutputWriteClaim:
    def __init__(self, paths):
        self._paths = frozenset(paths)
        self._owner_thread = threading.get_ident()
        self._active = True

    def prepare_text(self, path):
        owned = self._owned_path(path)
        _prepare_text_output(owned)
        if read_output_metadata(owned).get(OUTPUT_KIND_FIELD) != (
            OUTPUT_KIND_BINARY
        ):
            message = f"output provenance changed: {owned}"
            raise ValueError(message)

    def finalize_text(self, path):
        _finalize_text_output(self._owned_path(path))

    def declare_terminal(self, path):
        owned = self._owned_path(path)
        _declare_terminal_output(owned)
        if read_output_metadata(owned).get(OUTPUT_KIND_FIELD) != (
            OUTPUT_KIND_TERMINAL
        ):
            message = f"terminal output provenance changed: {owned}"
            raise ValueError(message)

    def remove_output(self, path):
        _remove_output(self._owned_path(path))

    def _owned_path(self, path):
        if threading.get_ident() != self._owner_thread:
            message = "output write claim belongs to another thread"
            raise RuntimeError(message)
        if not self._active:
            message = "output write claim has been released"
            raise RuntimeError(message)
        path = Path(path).resolve()
        if path not in self._paths:
            message = f"output path is not claimed: {path}"
            raise ValueError(message)
        return path

    def _release(self):
        self._active = False


@contextmanager
def claim_output_writes(paths):
    """Claim stable artifact locks without waiting for another writer."""
    paths = sorted({Path(path).resolve() for path in paths})
    descriptors = []
    try:
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = path.with_name(
                f".{path.name}{OUTPUT_WRITE_LOCK_SUFFIX}"
            )
            descriptor = os.open(
                lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
            )
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    message = f"output artifact lock is not a file: {lock_path}"
                    raise OSError(errno.EINVAL, message)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    message = f"output artifact busy: {path}"
                    raise OSError(errno.EBUSY, message) from error
            except BaseException:
                os.close(descriptor)
                raise
            descriptors.append(descriptor)
        claim = OutputWriteClaim(paths)
        try:
            yield claim
        finally:
            claim._release()
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


@contextmanager
def stream_text_output(path):
    """Keep a stream binary until its completed bytes validate as UTF-8."""
    with claim_output_writes((path,)) as claim:
        claim.prepare_text(path)
        yield
        claim.finalize_text(path)


def record_output(
    session_directory, data, *, kind, mime=None, filename="output.log"
):
    """Publish exact bytes with their producer-declared interpretation."""
    metadata = _validated_output_data(data, kind, mime)
    filename = re.sub(r"[^A-Za-z0-9._-]", "_", Path(filename).name)
    if not filename or filename in {".", ".."}:
        message = "output filename must contain safe characters"
        raise ValueError(message)
    if len(filename) > OUTPUT_FILENAME_MAX_CHARS:
        suffix = Path(filename).suffix
        filename = filename[: OUTPUT_FILENAME_MAX_CHARS - len(suffix)] + suffix
    session_directory = Path(session_directory).resolve()
    directory = session_directory / COMMAND_OUTPUT_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    with _stage_output(directory, data) as staged:
        path = new_output_path(session_directory, filename)
        with claim_output_writes((path,)):
            return _write_staged_output(path, staged, metadata, len(data))


def write_output(path, data, *, kind, mime=None):
    """Publish declared bytes at an unused reservation."""
    metadata = _validated_output_data(data, kind, mime)
    path = Path(path)
    _ensure_output_not_invalidated(path)
    with _stage_output(path.parent, data) as staged:
        with claim_output_writes((path,)):
            return _write_staged_output(path, staged, metadata, len(data))


def declare_terminal_output(path):
    """Declare terminal output from authoritative producer evidence."""
    path = Path(path)
    with claim_output_writes((path,)) as claim:
        claim.declare_terminal(path)


def _declare_terminal_output(path):
    _ensure_output_not_invalidated(path)
    metadata = read_output_metadata(path)
    if metadata[OUTPUT_KIND_FIELD] == OUTPUT_KIND_TERMINAL:
        _ensure_output_not_invalidated(path)
        return
    if metadata[OUTPUT_KIND_FIELD] != OUTPUT_KIND_UNKNOWN:
        message = f"output artifact has non-terminal metadata: {path}"
        raise ValueError(message)
    if path.stat().st_size:
        message = f"terminal output reservation must be empty: {path}"
        raise ValueError(message)
    try:
        _publish_metadata(
            _output_metadata_path(path),
            _validated_output_metadata(OUTPUT_KIND_TERMINAL, None),
            replace=False,
        )
    except FileExistsError:
        if (
            read_output_metadata(path)[OUTPUT_KIND_FIELD]
            != OUTPUT_KIND_TERMINAL
        ):
            message = f"output artifact has non-terminal metadata: {path}"
            raise ValueError(message) from None
    _ensure_output_not_invalidated(path)


def is_output_provenance_path(path):
    """Recognize the artifact owner's reserved sidecars and markers."""
    name = Path(path).name
    return name.startswith(".") and name.endswith((
        OUTPUT_METADATA_SUFFIX,
        OUTPUT_INVALIDATION_SUFFIX,
        OUTPUT_WRITE_LOCK_SUFFIX,
    ))


def invalidate_output_provenance(path):
    """Make existing or future output bytes ineligible for terminal replay."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    marker = _output_invalidation_path(path)
    try:
        _publish_metadata(
            marker, {OUTPUT_KIND_FIELD: OUTPUT_KIND_UNKNOWN}, replace=False
        )
    except FileExistsError:
        if not _output_invalidated(path):
            message = f"output provenance marker changed: {path}"
            raise ValueError(message) from None
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _prepare_text_output(path):
    """Mark a reserved output binary until its stream is validated."""
    metadata_path = _output_metadata_path(path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size:
        message = "text output reservation must be an empty regular file"
        raise ValueError(message)
    _ensure_output_not_invalidated(path)
    try:
        _publish_metadata(
            metadata_path,
            _validated_output_metadata(OUTPUT_KIND_BINARY, None),
            replace=False,
        )
    except FileExistsError:
        message = "text output reservation already has metadata"
        raise ValueError(message) from None
    _ensure_output_not_invalidated(path)


def _finalize_text_output(path):
    """Declare UTF-8 text after writing; invalid bytes remain binary."""
    if read_output_metadata(path) != {OUTPUT_KIND_FIELD: OUTPUT_KIND_BINARY}:
        message = "text output reservation does not have binary metadata"
        raise ValueError(message)
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        with path.open("rb") as source:
            while chunk := source.read(io.DEFAULT_BUFFER_SIZE):
                decoder.decode(chunk)
            decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return
    _publish_metadata(
        _output_metadata_path(path),
        _validated_output_metadata(OUTPUT_KIND_TEXT, None),
    )
    _ensure_output_not_invalidated(path)


def remove_output(path):
    """Remove an owned output and its metadata together."""
    path = Path(path)
    with claim_output_writes((path,)) as claim:
        claim.remove_output(path)


def _remove_output(path):
    if _output_invalidated(path):
        message = f"cannot remove invalidated output: {path}"
        raise ValueError(message)
    _read_output_metadata_file(path)
    path.unlink(missing_ok=True)
    _output_metadata_path(path).unlink(missing_ok=True)


def _validated_output_data(data, kind, mime):
    if not isinstance(data, bytes):
        message = "output data must be bytes"
        raise TypeError(message)
    metadata = _validated_output_metadata(kind, mime)
    if kind == OUTPUT_KIND_TEXT:
        data.decode("utf-8")
    return metadata


def _stage_output(directory, data):
    staged = tempfile.TemporaryFile(mode="w+b", dir=directory)
    try:
        staged.write(data)
        staged.flush()
        os.fsync(staged.fileno())
        staged.seek(0)
    except BaseException:
        staged.close()
        raise
    return staged


def _write_staged_output(path, staged, metadata, byte_count):
    _ensure_output_not_invalidated(path)
    try:
        original = path.stat()
    except FileNotFoundError:
        original = None
    if original is not None and (
        not stat.S_ISREG(original.st_mode) or original.st_size
    ):
        message = f"output reservation must be empty: {path}"
        raise ValueError(message)
    _publish_metadata(_output_metadata_path(path), metadata, replace=False)
    _ensure_output_not_invalidated(path)
    flags = os.O_WRONLY | os.O_APPEND
    if original is None:
        flags |= os.O_CREAT | os.O_EXCL
    descriptor = os.open(path, flags, 0o600)
    try:
        current = os.fstat(descriptor)
        if (
            current.st_size
            or not stat.S_ISREG(current.st_mode)
            or (
                original is not None
                and (current.st_dev, current.st_ino)
                != (original.st_dev, original.st_ino)
            )
        ):
            message = f"output reservation changed: {path}"
            raise ValueError(message)
        _ensure_output_not_invalidated(path)
        with os.fdopen(descriptor, "ab", closefd=False) as output:
            while chunk := staged.read(io.DEFAULT_BUFFER_SIZE):
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
    finally:
        os.close(descriptor)
    _ensure_output_not_invalidated(path)
    return {
        "status": "ok",
        "output_path": str(path),
        "bytes": byte_count,
        **metadata,
    }


def read_output_metadata(path):
    """Read a declared kind; absent metadata has unknown provenance."""
    path = Path(path)
    if not stat.S_ISREG(path.stat().st_mode):
        message = f"output artifact is not a regular file: {path}"
        raise ValueError(message)
    invalidated = _output_invalidated(path)
    metadata = _read_output_metadata_file(path)
    if invalidated:
        return {OUTPUT_KIND_FIELD: OUTPUT_KIND_UNKNOWN}
    if metadata is not None:
        return metadata
    if path.name.startswith(".") and path.name.endswith(OUTPUT_METADATA_SUFFIX):
        return {OUTPUT_KIND_FIELD: OUTPUT_KIND_TEXT}
    return {OUTPUT_KIND_FIELD: OUTPUT_KIND_UNKNOWN}


def _read_output_metadata_file(path):
    try:
        document = _read_provenance_json(_output_metadata_path(path))
    except FileNotFoundError:
        return None
    except (UnicodeError, ValueError) as error:
        message = f"invalid output metadata: {path}: {error}"
        raise ValueError(message) from error
    try:
        if not isinstance(document, dict) or document.keys() - {
            OUTPUT_KIND_FIELD,
            "mime",
        }:
            message = "metadata must contain only output_kind and optional MIME"
            raise ValueError(message)
        return _validated_output_metadata(
            document.get(OUTPUT_KIND_FIELD), document.get("mime")
        )
    except ValueError as error:
        message = f"invalid output metadata: {path}: {error}"
        raise ValueError(message) from error


def record_outputs(session_directory, contents):
    """Publish imported content, removing partial writes on failure."""
    results = []
    try:
        for content in contents:
            results.append(record_output(session_directory, **content))
    except BaseException as error:
        for result in results:
            path = Path(result["output_path"])
            try:
                remove_output(path)
            except (OSError, ValueError) as cleanup_error:
                error.add_note(f"Could not remove {path}: {cleanup_error}")
        raise
    return results


def _validated_output_metadata(kind, mime):
    if not isinstance(kind, str) or kind not in OUTPUT_KINDS:
        message = "output kind must be terminal, text, or binary"
        raise ValueError(message)
    if mime is not None and (
        not isinstance(mime, str)
        or not mime.strip()
        or any(
            ord(character) < 32 or ord(character) == 127 for character in mime
        )
    ):
        message = "output MIME must be nonempty text without controls"
        raise ValueError(message)
    metadata = {OUTPUT_KIND_FIELD: kind}
    if mime is not None:
        metadata["mime"] = mime
    return metadata


def _output_metadata_path(path):
    return path.with_name(f".{path.name}{OUTPUT_METADATA_SUFFIX}")


def _output_invalidation_path(path):
    return path.with_name(f".{path.name}{OUTPUT_INVALIDATION_SUFFIX}")


def _ensure_output_not_invalidated(path):
    if _output_invalidated(path):
        message = f"output artifact provenance is invalidated: {path}"
        raise ValueError(message)


def _output_invalidated(path):
    marker = _output_invalidation_path(path)
    try:
        value = _read_provenance_json(marker)
    except FileNotFoundError:
        return False
    except (UnicodeError, ValueError) as error:
        message = f"invalid output provenance marker: {path}: {error}"
        raise ValueError(message) from error
    if value != {OUTPUT_KIND_FIELD: OUTPUT_KIND_UNKNOWN}:
        message = f"invalid output provenance marker: {path}"
        raise ValueError(message)
    return True


def _read_provenance_json(path):
    # O_NONBLOCK prevents an untrusted FIFO from hanging the reader.
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        if error.errno == errno.ELOOP:
            message = f"provenance must not be a symlink: {path}"
            raise ValueError(message) from error
        raise
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            message = "provenance must be a single-link regular file"
            raise ValueError(message)
        with os.fdopen(
            descriptor, "r", encoding="utf-8", closefd=False
        ) as file:
            result = json.load(file)
        info = os.fstat(descriptor)
        if info.st_nlink != 1:
            message = "provenance link count changed during the read"
            raise ValueError(message)
        return result
    finally:
        os.close(descriptor)


def _publish_metadata(path, metadata, *, replace=True):
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as output:
            temporary_path = Path(output.name)
            json.dump(metadata, output)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        if replace:
            os.replace(temporary_path, path)
        else:
            # The sidecar must not replace a conflicting concurrent declaration.
            os.link(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
