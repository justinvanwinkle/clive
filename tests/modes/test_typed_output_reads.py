import threading
from contextlib import contextmanager
from pathlib import Path
from pathlib import PosixPath

import pytest

from clive.editing.undo import UndoManager
from clive.modes.base_text import BaseTextMode
from clive.output_artifacts import invalidate_output_provenance
from clive.output_artifacts import read_output_metadata
from clive.output_artifacts import record_output
from clive.read_context import ReadContext

REPLACE_CAPTURED_OUTPUT = """\
*** Begin Patch
*** Update File: {path}
@@
-{{"marker":"captured-command-output"}}
+{{"replacement":"tool-result"}}
*** End Patch
"""


def reader(root, *, max_read_bytes=10000, mode=BaseTextMode):
    return mode(
        root,
        UndoManager(root / "undo"),
        root,
        (),
        max_read_bytes=max_read_bytes,
    )


@contextmanager
def pause_artifact_read(replace):
    captured = threading.Event()
    replaced = threading.Event()

    class PausedPath(PosixPath):
        def read_bytes(self):
            data = super().read_bytes()
            captured.set()
            assert replaced.wait(5)
            return data

    def replace_after_capture():
        assert captured.wait(5)
        try:
            replace()
        finally:
            replaced.set()

    worker = threading.Thread(target=replace_after_capture)
    worker.start()
    try:
        yield PausedPath
    finally:
        replaced.set()
        worker.join(timeout=5)
    assert not worker.is_alive()


@pytest.mark.parametrize("data", [b"\x00\xff\x1b[2J", b"readable but binary"])
def test_binary_output_exact_read_returns_descriptor_only(tmp_path, data):
    artifact = record_output(
        tmp_path, data, kind="binary", mime="application/example"
    )
    result = reader(tmp_path).read("read", artifact["output_path"])
    assert result["status"] == "ok"
    assert result["output_kind"] == "binary"
    assert result["mime"] == "application/example"
    assert result["bytes"] == len(data)
    assert "content" not in result
    assert "raw_output_paths" not in result
    assert "binary" in result["hint"]
    assert len(list((tmp_path / "command_outputs").glob("*_output.log"))) == 1


def test_binary_output_read_does_not_spend_text_payload_limit(tmp_path):
    artifact = record_output(
        tmp_path, b"binary" * 100, kind="binary", mime="application/example"
    )
    result = reader(tmp_path, max_read_bytes=1).read(
        "read", artifact["output_path"]
    )
    assert result["status"] == "ok"
    assert result["bytes"] == 600


def test_repeated_binary_reads_and_new_readers_retain_the_descriptor(tmp_path):
    artifact = record_output(tmp_path, b"\xff", kind="binary")
    mode = reader(tmp_path)
    first = mode.read("first", artifact["output_path"])
    second = mode.read("second", artifact["output_path"])
    reopened = reader(tmp_path).read("reopened", artifact["output_path"])
    for result in (first, second, reopened):
        assert result["status"] == "ok"
        assert result["output_kind"] == "binary"
        assert result["bytes"] == 1
        assert "content" not in result


@pytest.mark.parametrize("strip", [False, True])
def test_declared_text_output_is_not_terminal_output(tmp_path, strip):
    data = b"one\r\n\x1b[31mtwo\x1b[0m\n"
    artifact = record_output(tmp_path, data, kind="text", mime="text/plain")
    mode = reader(tmp_path)
    context = ReadContext()
    result = mode.read(
        "read",
        artifact["output_path"],
        strip_ansi_colors=strip,
        read_context=context,
    )
    assert result["content"] == "one\r\n\x1b[31mtwo\x1b[0m\n"
    assert "raw_output_paths" not in result
    assert (
        mode.read(
            "again",
            artifact["output_path"],
            read_context=ReadContext((context.updates,)),
        )["status"]
        == "unchanged"
    )


def test_text_output_selection_uses_ordinary_text_display(tmp_path):
    artifact = record_output(tmp_path, b"first\nsecond\n", kind="text")
    result = reader(tmp_path).read(
        "range",
        artifact["output_path"],
        start_line=2,
        end_line=2,
        line_numbers=True,
    )
    assert "2 | second" in result["content"]
    assert "first" not in result["content"]
    assert "raw_output_paths" not in result


@pytest.mark.parametrize(
    "selection", [{"start_line": 2}, {"line_numbers": True}]
)
def test_binary_ranges_return_summary_not_payload(tmp_path, selection):
    artifact = record_output(
        tmp_path,
        b"never\necho\nthis",
        kind="binary",
        mime="application/example",
    )
    result = reader(tmp_path).read(
        "range", artifact["output_path"], **selection
    )
    assert result["status"] == "ok"
    assert result["file_count"] == 1
    assert "binary" in result["content"]
    assert "application/example" in result["content"]
    assert "never" not in result["content"]
    assert "raw_output_paths" not in result


def test_mixed_output_glob_preserves_each_declared_representation(tmp_path):
    text = record_output(tmp_path, b"text line\n", kind="text")
    binary = record_output(
        tmp_path, b"NEVER DISPLAY", kind="binary", mime="application/example"
    )
    terminal = record_output(tmp_path, b"\xff\x1b[31mred", kind="terminal")
    result = reader(tmp_path).read("all", "command_outputs/*_output.log")
    assert result["status"] == "ok"
    assert result["file_count"] == 3
    assert result["skipped_binary"] == 0
    assert "text line" in result["content"]
    assert "application/example" in result["content"]
    assert "NEVER DISPLAY" not in result["content"]
    for artifact in (text, binary, terminal):
        assert Path(artifact["output_path"]).name in result["content"]
    assert len(result["raw_output_paths"]) == 1
    assert (
        Path(result["raw_output_paths"][0]).read_bytes() == b"\xff\x1b[31mred"
    )
    assert Path(text["output_path"]).name in result["display_content"]
    assert "text line" not in result["display_content"]
    assert "binary" in result["display_content"]
    assert "NEVER DISPLAY" not in result["display_content"]


@pytest.mark.parametrize("selection", [{}, {"start_line": 1}])
def test_bad_metadata_fails_without_raw_terminal_fallback(tmp_path, selection):
    artifact = record_output(tmp_path, b"\xff", kind="binary")
    path = Path(artifact["output_path"])
    path.with_name(f".{path.name}.metadata.json").write_text("{}")
    with pytest.raises(ValueError, match="metadata"):
        reader(tmp_path).read("read", str(path), **selection)


def test_declared_terminal_output_still_preserves_raw_bytes(tmp_path):
    data = b"\xff\x1b[31mred\x1b[0m"
    path = Path(record_output(tmp_path, data, kind="terminal")["output_path"])
    result = reader(tmp_path).read("read", str(path))
    assert result["content"] == "\ufffdred"
    snapshot = Path(result["raw_output_paths"][0])
    assert snapshot.read_bytes() == data
    assert snapshot.with_name(f".{snapshot.name}.metadata.json").is_file()
    assert read_output_metadata(snapshot)["output_kind"] == "terminal"


@pytest.mark.parametrize("selection", [{}, {"start_line": 1}])
def test_terminal_read_rechecks_metadata_after_capture(tmp_path, selection):
    original = b'{"marker":"captured-command-output"}\n'
    artifact = record_output(tmp_path, original, kind="terminal")
    path = Path(artifact["output_path"])

    def replace():
        document = REPLACE_CAPTURED_OUTPUT.format(path=path)
        result = reader(tmp_path).patch("replace", document, [])
        assert result["status"] == "applied"

    with pause_artifact_read(replace) as paused_path:

        class CoordinatedReader(BaseTextMode):
            def resolve(self, value):
                return paused_path(value)

            def _selection_paths(self, path_value):
                return (paused_path(path_value),)

        mode = reader(tmp_path, mode=CoordinatedReader)
        result = mode.read("read", str(path), **selection)

    assert result["output_kind"] == "unknown"
    assert "captured-command-output" in result["content"]
    assert "raw_output_paths" not in result


def test_opaque_terminal_capture_survives_concurrent_invalidation(tmp_path):
    data = b"\xff\x1b[31mcaptured\x1b[0m"
    path = Path(record_output(tmp_path, data, kind="terminal")["output_path"])

    def replace():
        invalidate_output_provenance(path)
        path.write_bytes(b'{"replacement":"tool-result"}')

    with pause_artifact_read(replace) as paused_path:

        class PausedReader(BaseTextMode):
            def resolve(self, value):
                return paused_path(value)

        mode = reader(tmp_path, mode=PausedReader)
        result = mode.read("read", str(path))

    assert result["output_kind"] == "unknown"
    assert "raw_output_paths" not in result
    snapshot = Path(result["snapshot_path"])
    assert snapshot.read_bytes() == data
    assert read_output_metadata(snapshot)["output_kind"] == "binary"


def test_untyped_legacy_json_remains_readable_without_terminal_replay(tmp_path):
    path = tmp_path / "command_outputs" / "legacy.log"
    path.parent.mkdir()
    data = b'{"secret":"structured-result"}\n'
    path.write_bytes(data)
    result = reader(tmp_path).read("read", str(path))
    assert result["content"] == data.decode("utf-8")
    assert result["output_kind"] == "unknown"
    assert "raw_output_paths" not in result
    assert path.read_bytes() == data


@pytest.mark.parametrize("selection", [{}, {"start_line": 1}])
def test_untyped_invalid_bytes_remain_available_by_reference(
    tmp_path, selection
):
    path = tmp_path / "command_outputs" / "legacy.log"
    path.parent.mkdir()
    data = b"invalid\xff\x1b[31mred"
    path.write_bytes(data)

    result = reader(tmp_path).read("read", str(path), **selection)

    assert result["status"] == "ok"
    assert result["output_kind"] == "unknown"
    assert "raw_output_paths" not in result
    assert path.read_bytes() == data


def test_mixed_glob_keeps_unknown_json_for_model_not_terminal(tmp_path):
    native = record_output(tmp_path, b"\xff\x1b[31mred", kind="terminal")
    record_output(tmp_path, b'{"private":"typed-result"}', kind="text")
    record_output(tmp_path, b"42.5", kind="text")
    record_output(
        tmp_path, b"binary", kind="binary", mime='{"private":"mime-result"}'
    )
    unknown = (
        tmp_path / "command_outputs" / '{"private":"path-payload"}_output.log'
    )
    unknown.write_text('{"private":"structured-result"}\n')

    result = reader(tmp_path).read("all", "command_outputs/*_output.log")

    assert "structured-result" in result["content"]
    assert "typed-result" in result["content"]
    assert "42.5" in result["content"]
    assert "mime-result" in result["content"]
    assert "structured-result" not in result["display_content"]
    assert "typed-result" not in result["display_content"]
    assert "42.5" not in result["display_content"]
    assert "mime-result" not in result["display_content"]
    assert "path-payload" not in result["display_content"]
    assert any(
        item.get("output_kind") == "unknown"
        and item["path"].endswith(unknown.name)
        for item in result["context_files"]
    )
    assert (
        Path(result["raw_output_paths"][0]).read_bytes()
        == Path(native["output_path"]).read_bytes()
    )


def test_regular_non_output_file_behavior_is_unchanged(tmp_path):
    path = tmp_path / "binary.dat"
    path.write_bytes(b"\xff")
    assert reader(tmp_path).read("read", str(path))["status"] == "binary"
