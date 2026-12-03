from pathlib import Path

import pytest

from clive.editing.lsp_proposals import LspEditProposals
from clive.editing.undo import UndoManager
from clive.lsp_documents import DocumentSnapshot
from clive.modes.base_text import BaseTextMode
from clive.output_artifacts import read_output_metadata
from clive.output_artifacts import record_output


def edit(start, end, text, line=0):
    return {
        "range": {
            "start": {"line": line, "character": start},
            "end": {"line": line, "character": end},
        },
        "newText": text,
    }


def capture(store, source, edits, **options):
    return store.capture(
        edits,
        source_path=source,
        server="test",
        position_encoding="utf-16",
        **options,
    )


def router(tmp_path):
    undo = UndoManager(tmp_path / "undo")
    return BaseTextMode(
        tmp_path, undo, tmp_path / "session", (), max_read_bytes=100000
    )


def apply(store, proposal, target, key="apply"):
    changes = []
    result = store.apply(proposal["proposal_id"], key, target, changes)
    return result, changes


def test_proposal_applies_and_undo_restores_original_text(tmp_path):
    path = tmp_path / "file.py"
    path.write_text("name = 1\n")
    store = LspEditProposals(tmp_path / "proposals")
    proposal = capture(store, path, [edit(0, 4, "value")])
    assert path.read_text() == "name = 1\n"
    assert "-name = 1" in proposal["preview"]
    assert "+value = 1" in proposal["preview"]
    target = router(tmp_path)
    result, changes = apply(store, proposal, target)
    assert result["status"] == "applied"
    assert result["undoable"]
    assert result["diff"] == proposal["preview"]
    assert changes == [{"path": str(path), "kind": "modified"}]
    assert path.read_text() == "value = 1\n"
    assert target.undo("undo", "apply", [])["status"] == "reverted"
    assert path.read_text() == "name = 1\n"
    with pytest.raises(ValueError, match="consumed"):
        store.application_records(proposal["proposal_id"])


def test_proposal_invalidates_terminal_artifact_provenance(tmp_path):
    session = tmp_path / "session"
    artifact = record_output(session, b"old\n", kind="terminal")
    path = Path(artifact["output_path"])
    store = LspEditProposals(tmp_path / "proposals")
    proposal = capture(store, path, [edit(0, 3, "new")])

    result, _changes = apply(store, proposal, router(tmp_path))

    assert result["status"] == "applied"
    assert path.read_text() == "new\n"
    assert read_output_metadata(path)["output_kind"] == "unknown"


def test_stale_multifile_proposal_writes_nothing(tmp_path):
    paths = [tmp_path / name for name in ("a.py", "b.py")]
    for path in paths:
        path.write_text("old\n")
    store = LspEditProposals(tmp_path / "proposals")
    proposal = capture(
        store,
        paths[0],
        {"changes": {path.as_uri(): [edit(0, 3, "new")] for path in paths}},
    )
    paths[1].write_text("changed\n")
    result, changes = apply(store, proposal, router(tmp_path))
    assert result["status"] == "conflict"
    assert changes == []
    assert paths[0].read_text() == "old\n"
    assert paths[1].read_text() == "changed\n"


@pytest.mark.parametrize("before", ["😀x\r\nlast", "😀x\rlast", "😀x", "😀x\n"])
def test_unicode_crlf_and_eof_are_preserved(tmp_path, before):
    path = tmp_path / "file.py"
    path.write_bytes(before.encode())
    store = LspEditProposals(tmp_path / "proposals")
    proposal = capture(store, path, [edit(2, 3, "Y")])
    assert apply(store, proposal, router(tmp_path))[0]["status"] == "applied"
    assert path.read_bytes() == before.replace("x", "Y").encode()


def test_same_position_insertions_preserve_array_order(tmp_path):
    path = tmp_path / "file.py"
    path.write_text("xy")
    store = LspEditProposals(tmp_path / "proposals")
    proposal = capture(store, path, [edit(1, 1, "A"), edit(1, 1, "B")])
    apply(store, proposal, router(tmp_path))
    assert path.read_text() == "xABy"


def test_invalid_unicode_replacement_fails_before_saving_proposal(tmp_path):
    path = tmp_path / "file.py"
    path.write_text("old")
    directory = tmp_path / "proposals"
    store = LspEditProposals(directory)
    with pytest.raises(UnicodeEncodeError):
        capture(store, path, [edit(0, 3, "\ud800")])
    assert path.read_text() == "old"
    assert not directory.exists()


@pytest.mark.parametrize(
    ("edits", "message"),
    [
        ([edit(0, 3, "a"), edit(2, 4, "b")], "overlapping"),
        ([edit(0, 3, "a"), edit(2, 2, "b")], "overlapping"),
        ([edit(-1, 1, "a")], None),
        ([edit(1, 2, "a")], None),
    ],
)
def test_invalid_or_overlapping_ranges_are_rejected(tmp_path, edits, message):
    path = tmp_path / "file.py"
    path.write_text("😀xy")
    store = LspEditProposals(tmp_path / "proposals")
    with pytest.raises(ValueError, match=message):
        capture(store, path, edits)
    assert path.read_text() == "😀xy"


def test_versioned_edits_require_matching_snapshot(tmp_path):
    path = tmp_path / "file.py"
    path.write_text("old")
    value = {
        "documentChanges": [
            {
                "textDocument": {"uri": path.as_uri(), "version": 4},
                "edits": [edit(0, 3, "new")],
            }
        ]
    }
    store = LspEditProposals(tmp_path / "proposals")
    with pytest.raises(ValueError, match="version"):
        capture(store, path, value)
    with pytest.raises(ValueError, match="version"):
        capture(
            store,
            path,
            value,
            documents={path.as_uri(): DocumentSnapshot(3, "old")},
        )
    proposal = capture(
        store,
        path,
        value,
        documents={path.as_uri(): DocumentSnapshot(4, "old")},
    )
    assert apply(store, proposal, router(tmp_path))[0]["status"] == "applied"


def test_persistent_proposal_and_invalid_ids(tmp_path):
    path = tmp_path / "file.py"
    path.write_text("old")
    directory = tmp_path / "proposals"
    proposal = capture(LspEditProposals(directory), path, [edit(0, 3, "new")])
    restored = LspEditProposals(directory)
    assert apply(restored, proposal, router(tmp_path))[0]["status"] == "applied"
    for value in ("../outside", "missing", "0" * 32):
        with pytest.raises(ValueError):
            restored.application_records(value)
    with pytest.raises(TypeError):
        restored.application_records(None)


@pytest.mark.parametrize("operation", ["create", "rename", "delete"])
def test_resource_operations_rejected(tmp_path, operation):
    path = tmp_path / "file.py"
    path.write_text("old")
    store = LspEditProposals(tmp_path / "proposals")
    with pytest.raises(ValueError, match="resource"):
        capture(
            store,
            path,
            {"documentChanges": [{"kind": operation, "uri": path.as_uri()}]},
        )
    assert path.read_text() == "old"


def test_snapshot_stale_at_capture_and_unconfirmed_annotation_fail(tmp_path):
    path = tmp_path / "file.py"
    path.write_text("old")
    store = LspEditProposals(tmp_path / "proposals")
    with pytest.raises(ValueError, match="changed"):
        capture(
            store,
            path,
            [edit(0, 3, "new")],
            documents={path.as_uri(): DocumentSnapshot(1, "older")},
        )
    with pytest.raises(ValueError, match="confirmation"):
        capture(
            store,
            path,
            {
                "changes": {
                    path.as_uri(): [{**edit(0, 3, "new"), "annotationId": "a"}]
                },
                "changeAnnotations": {
                    "a": {"label": "danger", "needsConfirmation": True}
                },
            },
        )


@pytest.mark.parametrize(("encoding", "start"), [("utf-8", 4), ("utf-32", 1)])
def test_other_position_encodings(tmp_path, encoding, start):
    path = tmp_path / "file.py"
    path.write_text("😀x")
    store = LspEditProposals(tmp_path / "proposals")
    proposal = store.capture(
        [edit(start, start + 1, "y")],
        source_path=path,
        server="test",
        position_encoding=encoding,
    )
    assert apply(store, proposal, router(tmp_path))[0]["status"] == "applied"
    assert path.read_text() == "😀y"


@pytest.mark.parametrize("text", ["", "new", "new\n", "new\r\n"])
def test_insertion_into_empty_file_and_noop(tmp_path, text):
    path = tmp_path / "file.py"
    path.write_text("")
    store = LspEditProposals(tmp_path / "proposals")
    proposal = capture(store, path, [edit(0, 0, text)])
    if not text:
        assert proposal["files"] == []
        with pytest.raises(ValueError, match="no changes"):
            store.application_records(proposal["proposal_id"])
    else:
        assert (
            apply(store, proposal, router(tmp_path))[0]["status"] == "applied"
        )
    assert path.read_bytes() == text.encode()


@pytest.mark.parametrize(
    "uri",
    [
        "https://example.test/source.py",
        "file://remote/source.py",
        "file:///tmp/source.py?",
        "file:///tmp/source.py#",
        "file:///tmp/source%QQ.py",
        "file:relative.py",
        "file:///tmp/source%0A.py",
    ],
)
def test_invalid_target_uri_cannot_create_proposal(tmp_path, uri):
    store = LspEditProposals(tmp_path / "proposals")
    with pytest.raises(ValueError):
        capture(
            store, tmp_path / "unused", {"changes": {uri: [edit(0, 0, "x")]}}
        )
    assert not (tmp_path / "proposals").exists()


def test_apply_touches_only_files_retained_in_the_proposal(tmp_path):
    first, second = tmp_path / "first.py", tmp_path / "second.py"
    first.write_text("old")
    second.write_text("old")
    store = LspEditProposals(tmp_path / "proposals")
    proposal = capture(store, first, [edit(0, 3, "new")])
    changes = []
    result = store.apply(
        proposal["proposal_id"], "apply", router(tmp_path), changes
    )
    assert result["status"] == "applied"
    assert changes == [{"path": str(first), "kind": "modified"}]
    assert first.read_text() == "new"
    assert second.read_text() == "old"
