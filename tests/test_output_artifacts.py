import errno
import io
import json
import os
import select
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from pathlib import PosixPath
from threading import Barrier
from threading import Event

import pytest

from clive import output_artifacts
from clive.constants import OUTPUT_INVALIDATION_SUFFIX
from clive.constants import OUTPUT_WRITE_LOCK_SUFFIX
from clive.output_artifacts import capture_output
from clive.output_artifacts import declare_terminal_output
from clive.output_artifacts import read_output_metadata
from clive.output_artifacts import record_output
from clive.output_artifacts import write_output


def test_capture_terminal_prefix_preserves_bytes_and_reports_truncation(
    tmp_path,
):
    data = b"\xff\x1b[31mred\x1b[0m"
    path = Path(record_output(tmp_path, data, kind="terminal")["output_path"])

    capture = capture_output(path, kinds=("terminal",), prefix=8)

    assert capture.metadata == {"output_kind": "terminal"}
    assert capture.data == data[:8]
    assert capture.more


def test_capture_replaced_file_discards_provenance(tmp_path):
    data = b"first version"
    path = Path(record_output(tmp_path, data, kind="terminal")["output_path"])
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"second version")

    class ReplacedPath(PosixPath):
        def read_bytes(self):
            captured = super().read_bytes()
            replacement.replace(self)
            return captured

    capture = capture_output(ReplacedPath(path))

    assert capture.changed
    assert capture.metadata == {"output_kind": "unknown"}
    assert capture.data == data


def test_output_write_claim_excludes_concurrent_writer_and_preserves_bytes(
    tmp_path,
):
    path = tmp_path / "artifact.log"
    data = b"existing artifact bytes"
    path.write_bytes(data)
    entered = Event()
    release = Event()

    def hold_claim():
        with output_artifacts.claim_output_writes((path,)):
            entered.set()
            assert release.wait(5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(hold_claim)
        try:
            assert entered.wait(5)
            with pytest.raises(OSError, match="busy"):
                with output_artifacts.claim_output_writes((path,)):
                    pass
        finally:
            release.set()
        future.result(timeout=5)

    with output_artifacts.claim_output_writes((path,)):
        assert path.read_bytes() == data


def test_output_write_claim_releases_partial_multi_path_acquisition(tmp_path):
    first = tmp_path / "a.log"
    second = tmp_path / "b.log"
    first.write_bytes(b"first")
    second.write_bytes(b"second")

    with output_artifacts.claim_output_writes((second,)):
        with pytest.raises(OSError, match="busy"):
            with output_artifacts.claim_output_writes((second, first, first)):
                pass
        with output_artifacts.claim_output_writes((first,)):
            assert first.read_bytes() == b"first"

    assert second.read_bytes() == b"second"


def test_output_write_claim_creates_parent_and_keeps_one_stable_lock(tmp_path):
    path = tmp_path / "nested" / "artifact.log"
    lock = path.with_name(f".{path.name}{OUTPUT_WRITE_LOCK_SUFFIX}")

    with output_artifacts.claim_output_writes((path,)):
        first = lock.stat()
        assert not path.exists()

    with output_artifacts.claim_output_writes((path,)):
        second = lock.stat()

    assert (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def test_output_write_claim_resolves_parent_symlink_aliases(tmp_path):
    directory = tmp_path / "actual"
    directory.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(directory, target_is_directory=True)
    actual = directory / "artifact.log"
    actual.write_bytes(b"content")

    with output_artifacts.claim_output_writes((actual,)):
        with pytest.raises(OSError, match="busy"):
            with output_artifacts.claim_output_writes((alias / actual.name,)):
                pass

    assert actual.read_bytes() == b"content"


def test_output_claim_finalizes_and_removes_only_its_artifact(tmp_path):
    path = tmp_path / "artifact.log"
    other = tmp_path / "other.log"
    path.touch()
    other.write_bytes(b"untouched")

    with output_artifacts.claim_output_writes((path,)) as claim:
        claim.prepare_text(path)
        path.write_text("result")
        claim.finalize_text(path)
        assert read_output_metadata(path)["output_kind"] == "text"
        with pytest.raises(ValueError, match="not claimed"):
            claim.remove_output(other)
        claim.remove_output(path)

    assert not path.exists()
    assert other.read_bytes() == b"untouched"


def test_output_claim_cannot_be_used_after_release_or_from_another_thread(
    tmp_path,
):
    path = tmp_path / "artifact.log"
    path.touch()

    with output_artifacts.claim_output_writes((path,)) as claim:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(claim.declare_terminal, path)
            with pytest.raises(RuntimeError, match="another thread"):
                future.result(timeout=5)

    with pytest.raises(RuntimeError, match="released"):
        claim.declare_terminal(path)
    assert read_output_metadata(path)["output_kind"] == "unknown"


def test_output_write_claim_releases_after_exception(tmp_path):
    path = tmp_path / "artifact.log"
    path.write_bytes(b"content")
    message = "stop"

    with pytest.raises(RuntimeError, match="stop"):
        with output_artifacts.claim_output_writes((path,)):
            raise RuntimeError(message)

    with output_artifacts.claim_output_writes((path,)):
        assert path.read_bytes() == b"content"


@pytest.mark.parametrize("operation", ["declare", "claim", "remove", "write"])
def test_output_operations_do_not_write_while_claimed(tmp_path, operation):
    path = tmp_path / "artifact.log"
    path.write_bytes(b"preserved")

    def reclaim():
        with output_artifacts.claim_output_writes((path,)):
            pass

    actions = {
        "declare": lambda: declare_terminal_output(path),
        "claim": reclaim,
        "remove": lambda: output_artifacts.remove_output(path),
        "write": lambda: write_output(path, b"replacement", kind="text"),
    }

    with output_artifacts.claim_output_writes((path,)):
        with pytest.raises(OSError, match="busy"):
            actions[operation]()

    assert path.read_bytes() == b"preserved"
    assert read_output_metadata(path) == {"output_kind": "unknown"}


@pytest.mark.parametrize(
    "operation",
    [
        output_artifacts.OutputWriteClaim.prepare_text,
        output_artifacts.OutputWriteClaim.finalize_text,
    ],
)
def test_text_output_operations_reject_unclaimed_path(tmp_path, operation):
    owned = tmp_path / "owned.log"
    other = tmp_path / "other.log"
    other.write_bytes(b"preserved")

    with output_artifacts.claim_output_writes((owned,)) as claim:
        with pytest.raises(ValueError, match="not claimed"):
            operation(claim, other)

    assert other.read_bytes() == b"preserved"
    assert read_output_metadata(other) == {"output_kind": "unknown"}


def test_output_write_claim_is_released_after_process_exit(tmp_path):
    path = tmp_path / "artifact.log"
    path.write_bytes(b"content")
    program = (
        "import sys; from clive.output_artifacts import claim_output_writes; "
        "claim = claim_output_writes((sys.argv[1],)); claim.__enter__(); "
        "print('ready', flush=True); sys.stdin.read(1)"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", program, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        readable, _, _ = select.select([process.stdout], [], [], 5)
        assert readable
        assert process.stdout.readline() == b"ready\n"
        with pytest.raises(OSError, match="busy"):
            with output_artifacts.claim_output_writes((path,)):
                pass
        process.kill()
        process.wait(timeout=5)
        with output_artifacts.claim_output_writes((path,)):
            assert path.read_bytes() == b"content"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()


def test_write_output_publishes_at_reserved_path(tmp_path):
    path = tmp_path / "reserved.log"
    path.touch()
    data = b'{"result":"complete"}\n'
    result = write_output(path, data, kind="text", mime="application/json")
    assert result["output_path"] == str(path)
    assert path.read_bytes() == data
    assert read_output_metadata(path) == {
        "output_kind": "text",
        "mime": "application/json",
    }
    assert set(tmp_path.iterdir()) == {
        path,
        path.with_name(f".{path.name}.metadata.json"),
        path.with_name(f".{path.name}{OUTPUT_WRITE_LOCK_SUFFIX}"),
    }


@pytest.mark.parametrize(
    ("suffix", "kind"),
    [("🚀".encode(), "text"), (b"\xff", "binary"), (b"\xe2\x82", "binary")],
)
def test_streamed_text_keeps_binary_kind_until_utf8_is_validated(
    tmp_path, suffix, kind
):
    path = tmp_path / "stream.log"
    path.touch()
    with output_artifacts.claim_output_writes((path,)) as claim:
        claim.prepare_text(path)
        assert read_output_metadata(path)["output_kind"] == "binary"

        data = b"a" * (io.DEFAULT_BUFFER_SIZE - 1) + suffix
        path.write_bytes(data)
        claim.finalize_text(path)

    assert read_output_metadata(path)["output_kind"] == kind
    assert path.read_bytes() == data


def test_stream_reservation_never_overwrites_existing_metadata(tmp_path):
    path = tmp_path / "existing.log"
    path.touch()
    write_output(path, b"", kind="terminal")

    with output_artifacts.claim_output_writes((path,)) as claim:
        with pytest.raises(ValueError, match="already has metadata"):
            claim.prepare_text(path)

    assert read_output_metadata(path)["output_kind"] == "terminal"


def test_stream_reservation_does_not_relabel_existing_bytes(tmp_path):
    path = tmp_path / "existing.log"
    path.write_bytes(b"existing native output")

    with output_artifacts.claim_output_writes((path,)) as claim:
        with pytest.raises(ValueError, match="empty regular file"):
            claim.prepare_text(path)

    assert read_output_metadata(path)["output_kind"] == "unknown"
    assert path.read_bytes() == b"existing native output"


@pytest.mark.parametrize(
    ("data", "options", "error"),
    [
        (b"text", {"kind": "unknown"}, ValueError),
        (b"text", {"kind": "text", "mime": "bad\n"}, ValueError),
        (b"\xff", {"kind": "text"}, UnicodeDecodeError),
        ("not bytes", {"kind": "text"}, TypeError),
    ],
)
def test_write_output_validates_before_mutation(tmp_path, data, options, error):
    path = tmp_path / "reserved.log"
    path.write_bytes(b"original reservation")
    with pytest.raises(error):
        write_output(path, data, **options)
    assert path.read_bytes() == b"original reservation"
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("file_size_limit", [1, 128])
def test_failed_reserved_output_publication_preserves_reservation(
    tmp_path, file_size_limit
):
    program = f"""
import resource
import signal
from pathlib import Path
from clive.output_artifacts import write_output

root = Path({str(tmp_path)!r})
path = root / 'reserved.log'
path.touch()
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
limit = {file_size_limit}
resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
try:
    write_output(path, b'x' * 1024, kind='text')
except OSError:
    assert path.read_bytes() == b''
    assert list(root.iterdir()) == [path]
else:
    raise AssertionError('filesystem limit did not reject the write')
"""
    result = subprocess.run(
        [sys.executable, "-c", program],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result.stdout.decode()


@pytest.mark.parametrize(
    ("kind", "mime", "data"),
    [
        ("binary", "application/octet-stream", b"\xff\x00\x1b[31m"),
        ("terminal", None, b"\xff\x1b[31mred\r"),
        ("text", "text/plain;charset=utf-8", "hello 🚀\r\n".encode()),
        ("binary", "application/example", b"valid UTF-8 but binary"),
        ("text", None, b""),
    ],
)
def test_record_preserves_bytes_and_reopens_declared_kind(
    tmp_path, kind, mime, data
):
    result = record_output(tmp_path, data, kind=kind, mime=mime)
    path = Path(result["output_path"])
    assert path.parent == tmp_path / "command_outputs"
    assert path.name.endswith("_output.log")
    assert path.read_bytes() == data
    assert result["status"] == "ok"
    assert result["bytes"] == len(data)
    expected = {"output_kind": kind}
    if mime is not None:
        expected["mime"] = mime
    assert read_output_metadata(Path(str(path))) == expected
    assert result.items() >= expected.items()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    metadata = path.with_name(f".{path.name}.metadata.json")
    assert stat.S_IMODE(metadata.stat().st_mode) == 0o600
    assert json.loads(metadata.read_text()) == expected


def test_identical_content_is_not_deduplicated(tmp_path):
    first = record_output(tmp_path, b"same", kind="binary", mime=None)
    second = record_output(tmp_path, b"same", kind="binary", mime=None)
    assert first["output_path"] != second["output_path"]
    assert Path(first["output_path"]).read_bytes() == b"same"
    assert Path(second["output_path"]).read_bytes() == b"same"


@pytest.mark.parametrize(
    ("data", "kind", "mime", "error", "match"),
    [
        (b"\xff", "text", "text/plain", UnicodeDecodeError, None),
        (b"\xe2\x82", "text", "text/plain", UnicodeDecodeError, None),
        (b"content", "image", None, ValueError, "output kind"),
        (b"content", "", None, ValueError, "output kind"),
        (b"content", None, None, ValueError, "output kind"),
        (b"content", [], None, ValueError, "output kind"),
        (b"content", "text", "", ValueError, "MIME"),
        (b"content", "text", 42, ValueError, "MIME"),
        (b"content", "text", "text/plain\n", ValueError, "MIME"),
        ("text", "text", None, TypeError, "bytes"),
    ],
)
def test_record_output_rejects_invalid_input_before_creating_files(
    tmp_path, data, kind, mime, error, match
):
    with pytest.raises(error, match=match):
        record_output(tmp_path, data, kind=kind, mime=mime)
    assert list(tmp_path.iterdir()) == []


def test_legacy_output_without_metadata_has_unknown_provenance(tmp_path):
    path = tmp_path / "existing.log"
    data = b'{"metadata":"opaque"}'
    path.write_bytes(data)
    assert read_output_metadata(path) == {"output_kind": "unknown"}
    assert path.read_bytes() == data


def test_terminal_declaration_allows_active_terminal_output(tmp_path):
    path = tmp_path / "command.log"
    path.touch()
    declare_terminal_output(path)
    data = b'\x1b[31m{"value":1}\xff\x1b[0m'
    path.write_bytes(data)
    declare_terminal_output(path)

    assert read_output_metadata(path) == {"output_kind": "terminal"}
    assert path.read_bytes() == data


def test_terminal_declaration_rejects_nonempty_unknown_output(tmp_path):
    path = tmp_path / "unknown.log"
    data = b'{"result":"private"}'
    path.write_bytes(data)

    with pytest.raises(ValueError, match="empty"):
        declare_terminal_output(path)

    assert read_output_metadata(path) == {"output_kind": "unknown"}
    assert path.read_bytes() == data
    assert not path.with_name(f".{path.name}.metadata.json").exists()


def test_terminal_declaration_preserves_existing_terminal_metadata(tmp_path):
    path = tmp_path / "command.log"
    data = b"\xff\x1b[31mred\x1b[0m"
    write_output(path, data, kind="terminal", mime="application/example")

    declare_terminal_output(path)

    assert read_output_metadata(path) == {
        "output_kind": "terminal",
        "mime": "application/example",
    }
    assert path.read_bytes() == data


def test_concurrent_terminal_declarations_preserve_bytes(tmp_path):
    path = tmp_path / "command.log"
    path.touch()
    barrier = Barrier(2, timeout=2)

    def declare():
        barrier.wait()
        try:
            declare_terminal_output(path)
        except OSError as error:
            if error.errno != errno.EBUSY:
                raise
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(declare) for _ in range(2)]
        results = [future.result(timeout=5) for future in futures]

    assert any(results)
    declare_terminal_output(path)
    assert read_output_metadata(path) == {"output_kind": "terminal"}
    assert path.read_bytes() == b""


def test_concurrent_output_publishers_do_not_overwrite_each_other(tmp_path):
    path = tmp_path / "output.log"
    path.touch()
    barrier = Barrier(2, timeout=2)

    def publish(data):
        barrier.wait()
        try:
            write_output(path, data, kind="text")
        except FileExistsError, ValueError:
            return None
        except OSError as error:
            if error.errno != errno.EBUSY:
                raise
            return None
        return data

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(publish, value) for value in (b"first", b"second")
        ]
        results = [future.result(timeout=5) for future in futures]

    successful = [result for result in results if result is not None]
    assert len(successful) == 1
    assert path.read_bytes() == successful[0]
    assert read_output_metadata(path) == {"output_kind": "text"}


@pytest.mark.parametrize("kind", ["text", "binary"])
def test_terminal_declaration_rejects_conflicting_metadata(tmp_path, kind):
    path = tmp_path / "output.log"
    data = b"existing output"
    write_output(path, data, kind=kind)
    sidecar = path.with_name(f".{path.name}.metadata.json")
    original_metadata = sidecar.read_bytes()

    with pytest.raises(ValueError, match="non-terminal metadata"):
        declare_terminal_output(path)

    assert sidecar.read_bytes() == original_metadata
    assert path.read_bytes() == data


def test_terminal_declaration_rejects_malformed_metadata(tmp_path):
    path = tmp_path / "output.log"
    path.write_bytes(b"unchanged bytes")
    sidecar = path.with_name(f".{path.name}.metadata.json")
    sidecar.write_text("{")

    with pytest.raises(ValueError, match="invalid output metadata"):
        declare_terminal_output(path)

    assert sidecar.read_text() == "{"
    assert path.read_bytes() == b"unchanged bytes"


def test_invalidation_persists_unknown_without_changing_output(tmp_path):
    path = tmp_path / "command.log"
    data = b"\xff\x1b[31mred\x1b[0m"
    write_output(path, data, kind="terminal")
    sidecar = path.with_name(f".{path.name}.metadata.json")
    original_metadata = sidecar.read_bytes()

    output_artifacts.invalidate_output_provenance(path)

    assert sidecar.read_bytes() == original_metadata
    assert read_output_metadata(path) == {"output_kind": "unknown"}
    assert path.read_bytes() == data
    with pytest.raises(ValueError):
        declare_terminal_output(path)


def test_invalidation_does_not_create_the_output_file(tmp_path):
    path = tmp_path / "nested" / "not-yet-created.log"

    output_artifacts.invalidate_output_provenance(path)

    assert not path.exists()
    with pytest.raises(ValueError, match="invalidated"):
        write_output(path, b"unexpected", kind="terminal")
    assert not path.exists()
    path.write_bytes(b'{"data":"later"}')
    assert read_output_metadata(path) == {"output_kind": "unknown"}


def test_invalidated_output_is_not_removed(tmp_path):
    path = tmp_path / "command.log"
    data = b"retain the edited output"
    write_output(path, data, kind="terminal")
    output_artifacts.invalidate_output_provenance(path)

    with pytest.raises(ValueError, match="invalidated"):
        output_artifacts.remove_output(path)

    assert path.read_bytes() == data
    assert read_output_metadata(path) == {"output_kind": "unknown"}


@pytest.mark.parametrize("invalidate_first", [True, False])
def test_invalidation_and_terminal_declaration_never_restore_provenance(
    tmp_path, invalidate_first
):
    path = tmp_path / "command.log"
    path.touch()
    first_done = Event()

    def declare():
        if invalidate_first:
            assert first_done.wait(2)
            with pytest.raises(ValueError, match="invalidated"):
                declare_terminal_output(path)
        else:
            declare_terminal_output(path)
            first_done.set()

    def invalidate():
        if not invalidate_first:
            assert first_done.wait(2)
        output_artifacts.invalidate_output_provenance(path)
        if invalidate_first:
            first_done.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(declare), pool.submit(invalidate)]
        for future in futures:
            future.result(timeout=5)

    assert read_output_metadata(path) == {"output_kind": "unknown"}
    assert path.read_bytes() == b""


@pytest.mark.parametrize(
    "document", ["{", "{}", "[]", '{"output_kind":"unknown","extra":true}']
)
def test_invalid_marker_fails_closed_without_changing_content(
    tmp_path, document
):
    path = tmp_path / "command.log"
    path.write_bytes(b"preserved output")
    marker = path.with_name(f".{path.name}{OUTPUT_INVALIDATION_SUFFIX}")
    marker.write_text(document)

    with pytest.raises(ValueError, match="provenance marker"):
        read_output_metadata(path)
    with pytest.raises(ValueError, match="provenance marker"):
        output_artifacts.invalidate_output_provenance(path)

    assert path.read_bytes() == b"preserved output"
    assert marker.read_text() == document


def test_artifact_owner_identifies_reserved_provenance_names(tmp_path):
    assert output_artifacts.is_output_provenance_path(
        tmp_path / ".output.log.metadata.json"
    )
    assert output_artifacts.is_output_provenance_path(
        tmp_path / f".output.log{OUTPUT_INVALIDATION_SUFFIX}"
    )
    assert output_artifacts.is_output_provenance_path(
        tmp_path / f".output.log{OUTPUT_WRITE_LOCK_SUFFIX}"
    )
    assert not output_artifacts.is_output_provenance_path(
        tmp_path / "output.log"
    )


def test_write_output_never_overwrites_unknown_tombstone(tmp_path):
    path = tmp_path / "edited.log"
    data = b"preexisting bytes"
    path.write_bytes(data)
    output_artifacts.invalidate_output_provenance(path)

    with pytest.raises((FileExistsError, ValueError)):
        write_output(path, b"new bytes", kind="terminal")

    assert path.read_bytes() == data
    assert read_output_metadata(path) == {"output_kind": "unknown"}


def test_write_output_does_not_delete_conflicting_metadata(tmp_path):
    path = tmp_path / "existing.log"
    data = b"preexisting bytes"
    write_output(path, data, kind="text")
    sidecar = path.with_name(f".{path.name}.metadata.json")
    original_metadata = sidecar.read_bytes()

    with pytest.raises((FileExistsError, ValueError)):
        write_output(path, b"new bytes", kind="terminal")

    assert path.read_bytes() == data
    assert sidecar.read_bytes() == original_metadata


def test_write_output_does_not_overwrite_nonempty_untyped_file(tmp_path):
    path = tmp_path / "existing.log"
    data = b"preexisting bytes"
    path.write_bytes(data)

    with pytest.raises(ValueError, match="empty"):
        write_output(path, b"new bytes", kind="terminal")

    assert path.read_bytes() == data
    assert read_output_metadata(path) == {"output_kind": "unknown"}


@pytest.mark.parametrize("invalidate_first", [True, False])
def test_text_finalization_never_clears_invalidation(
    tmp_path, invalidate_first
):
    path = tmp_path / "filter.log"
    path.touch()
    with output_artifacts.claim_output_writes((path,)) as claim:
        claim.prepare_text(path)
        path.write_text("ordinary output")

        if invalidate_first:
            output_artifacts.invalidate_output_provenance(path)
            with pytest.raises(ValueError, match="binary metadata"):
                claim.finalize_text(path)
        else:
            claim.finalize_text(path)
            output_artifacts.invalidate_output_provenance(path)

    assert path.read_text() == "ordinary output"
    assert read_output_metadata(path) == {"output_kind": "unknown"}


def test_invalidation_remains_authoritative_if_older_sidecar_changes(tmp_path):
    path = tmp_path / "filter.log"
    path.touch()
    with output_artifacts.claim_output_writes((path,)) as claim:
        claim.prepare_text(path)
        path.write_text("ordinary output")
        output_artifacts.invalidate_output_provenance(path)
        sidecar = path.with_name(f".{path.name}.metadata.json")

        # Model an older finalizer that does not honor the current claim.
        sidecar.write_text('{"output_kind":"text"}')

    assert path.read_text() == "ordinary output"
    assert read_output_metadata(path) == {"output_kind": "unknown"}


def test_missing_artifact_is_not_invented(tmp_path):
    path = tmp_path / "missing.log"
    with pytest.raises(FileNotFoundError):
        read_output_metadata(path)
    with pytest.raises(FileNotFoundError):
        declare_terminal_output(path)
    assert not path.exists()


@pytest.mark.parametrize(
    "document",
    [
        "{",
        "[]",
        "{}",
        '{"output_kind":"unknown"}',
        '{"output_kind":"binary","mime":false}',
        '{"output_kind":"binary","surprise":true}',
    ],
)
def test_malformed_metadata_never_falls_back_to_terminal(tmp_path, document):
    path = tmp_path / "data.log"
    path.write_bytes(b"\xff\x00")
    path.with_name(f".{path.name}.metadata.json").write_text(document)
    with pytest.raises(ValueError, match="metadata"):
        read_output_metadata(path)
    assert path.read_bytes() == b"\xff\x00"


def test_non_utf8_metadata_never_falls_back_to_terminal(tmp_path):
    path = tmp_path / "data.log"
    path.write_bytes(b"content")
    path.with_name(f".{path.name}.metadata.json").write_bytes(b"\xff")
    with pytest.raises(ValueError, match="metadata"):
        read_output_metadata(path)


@pytest.mark.parametrize("kind", ["metadata", "marker"])
@pytest.mark.parametrize(
    "link_kind", ["symlink", "broken", "hardlink", "dir", "fifo"]
)
def test_invalid_provenance_paths_fail_closed_and_preserve_files(
    tmp_path, kind, link_kind
):
    path = tmp_path / "artifact.log"
    payload = b'{"secret":"private"}'
    if kind == "marker":
        write_output(path, payload, kind="terminal")
        suffix = OUTPUT_INVALIDATION_SUFFIX
        document = '{"output_kind":"unknown"}'
    else:
        path.write_bytes(payload)
        suffix = ".metadata.json"
        document = '{"output_kind":"terminal"}'
    foreign = tmp_path / "foreign.json"
    foreign.write_text(document)
    sidecar = path.with_name(f".{path.name}{suffix}")
    if link_kind == "symlink":
        sidecar.symlink_to(foreign)
    elif link_kind == "broken":
        sidecar.symlink_to(tmp_path / "missing.json")
    elif link_kind == "hardlink":
        os.link(foreign, sidecar)
    elif link_kind == "dir":
        sidecar.mkdir()
    else:
        os.mkfifo(sidecar)

    with pytest.raises(
        ValueError, match=r"metadata|provenance marker"
    ) as error:
        read_output_metadata(path)
    if link_kind in {"symlink", "broken"}:
        assert "symlink" in str(error.value)
    else:
        assert "single-link regular file" in str(error.value)
    with pytest.raises(ValueError, match=r"metadata|provenance marker"):
        declare_terminal_output(path)
    with pytest.raises(ValueError, match=r"metadata|provenance marker"):
        output_artifacts.remove_output(path)
    if kind == "marker":
        with pytest.raises(ValueError, match="provenance marker"):
            output_artifacts.invalidate_output_provenance(path)

    assert path.read_bytes() == payload
    assert foreign.read_text() == document
    assert sidecar.is_symlink() or sidecar.exists()


def test_invalidation_does_not_hide_invalid_metadata(tmp_path):
    path = tmp_path / "output.log"
    write_output(path, b"native output", kind="terminal")
    output_artifacts.invalidate_output_provenance(path)
    sidecar = path.with_name(f".{path.name}.metadata.json")
    foreign = tmp_path / "foreign.json"
    foreign.write_text('{"output_kind":"terminal"}')
    sidecar.unlink()
    sidecar.symlink_to(foreign)

    with pytest.raises(ValueError, match="invalid output metadata"):
        read_output_metadata(path)

    assert path.read_bytes() == b"native output"
    assert foreign.read_text() == '{"output_kind":"terminal"}'


def test_metadata_publication_link_window_fails_closed_then_recovers(tmp_path):
    path = tmp_path / "artifact.log"
    path.write_bytes(b"native output")
    temporary = tmp_path / "metadata.tmp"
    temporary.write_text('{"output_kind":"terminal"}')
    sidecar = path.with_name(f".{path.name}.metadata.json")
    os.link(temporary, sidecar)

    with pytest.raises(ValueError, match="invalid output metadata"):
        read_output_metadata(path)
    temporary.unlink()

    assert read_output_metadata(path) == {"output_kind": "terminal"}
    assert path.read_bytes() == b"native output"


@pytest.mark.parametrize("file_size_limit", [1, 128])
def test_failed_metadata_or_payload_write_removes_both_files(
    tmp_path, file_size_limit
):
    program = f"""
import resource
import signal
from pathlib import Path
from clive.output_artifacts import record_output

signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
limit = {file_size_limit}
resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
root = Path({str(tmp_path)!r})
try:
    record_output(root, b'x' * 1024, kind='binary', mime=None)
except OSError:
    assert list((root / 'command_outputs').iterdir()) == []
else:
    raise AssertionError('filesystem limit did not reject the write')
"""
    result = subprocess.run(
        [sys.executable, "-c", program],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result.stdout.decode()


def test_directory_is_not_an_output_artifact(tmp_path):
    with pytest.raises(ValueError, match="regular file"):
        read_output_metadata(tmp_path)
