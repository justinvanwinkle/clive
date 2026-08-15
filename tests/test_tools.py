import json

import pytest

from clive.tools import BuiltinToolServer
from clive.tools import ToolClient


@pytest.fixture
def workspace(tmp_path):
    server = BuiltinToolServer(tmp_path)
    return tmp_path, server, ToolClient(server)


def run_ops(client, *ops):
    output = client.call("fs", json.dumps({"ops": list(ops)}))
    return json.loads(output)["results"]


def patch_document(*body_lines):
    parts = ("*** Begin Patch", *body_lines, "*** End Patch")
    return "\n".join(parts)


def test_responses_tools_lowering_is_stable(workspace):
    _, _, client = workspace

    tools = client.responses_tools()

    assert len(tools) == 1
    tool = tools[0]
    assert tool["type"] == "function"
    assert tool["name"] == "fs"
    assert tool["strict"] is False
    assert tool["parameters"]["required"] == ["ops"]
    assert tools == client.responses_tools()


def test_read_serves_content_then_marker_then_diff(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "notes.txt").write_text("alpha\nbeta\n")

    first = run_ops(client, {"key": "r1", "op": "read", "path": "notes.txt"})
    second = run_ops(client, {"key": "r2", "op": "read", "path": "notes.txt"})
    (tmp_path / "notes.txt").write_text("alpha\nbeta\ngamma\n")
    third = run_ops(client, {"key": "r3", "op": "read", "path": "notes.txt"})

    assert first == [
        {
            "key": "r1",
            "status": "ok",
            "path": "notes.txt",
            "content": "alpha\nbeta\n",
        }
    ]
    assert second == [{"key": "r2", "status": "unchanged", "path": "notes.txt"}]
    assert third[0]["status"] == "changed"
    assert "+gamma" in third[0]["diff"]


def test_read_reports_missing_and_binary_files(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "blob.bin").write_bytes(b"\xff\xfe\x00")

    results = run_ops(
        client,
        {"key": "a", "op": "read", "path": "absent.txt"},
        {"key": "b", "op": "read", "path": "blob.bin"},
    )

    assert results[0]["status"] == "missing"
    assert results[1] == {
        "key": "b",
        "status": "binary",
        "path": "blob.bin",
        "bytes": 3,
    }


def test_patch_applies_add_update_and_delete_sections(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "keep.py").write_text("a\nb\n")
    (tmp_path / "gone.py").write_text("x\n")
    document = patch_document(
        "*** Update File: keep.py",
        "@@",
        " a",
        "-b",
        "+B",
        "*** Add File: fresh.py",
        "+created = True",
        "*** Delete File: gone.py",
    )

    results = run_ops(
        client, {"key": "p1", "op": "patch", "document": document}
    )

    assert results[0]["status"] == "applied"
    assert [f["status"] for f in results[0]["files"]] == ["applied"] * 3
    assert (tmp_path / "keep.py").read_text() == "a\nB\n"
    assert (tmp_path / "fresh.py").read_text() == "created = True\n"
    assert not (tmp_path / "gone.py").exists()


def test_patch_reports_partial_success_per_file(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "good.py").write_text("old\n")
    document = patch_document(
        "*** Update File: good.py",
        "@@",
        "-old",
        "+new",
        "*** Update File: missing.py",
        "@@",
        "-nope",
        "+never",
    )

    results = run_ops(
        client, {"key": "p1", "op": "patch", "document": document}
    )

    assert results[0]["status"] == "partial"
    statuses = {f["path"]: f["status"] for f in results[0]["files"]}
    assert statuses == {"good.py": "applied", "missing.py": "failed"}
    assert (tmp_path / "good.py").read_text() == "new\n"


def test_patch_move_renames_while_updating(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "old.py").write_text("value = 1\n")
    document = patch_document(
        "*** Update File: old.py",
        "*** Move to: new.py",
        "@@",
        "-value = 1",
        "+value = 2",
    )

    results = run_ops(
        client, {"key": "p1", "op": "patch", "document": document}
    )

    assert results[0]["files"][0]["moved_to"] == "new.py"
    assert not (tmp_path / "old.py").exists()
    assert (tmp_path / "new.py").read_text() == "value = 2\n"


def test_malformed_document_and_duplicate_keys_are_reported(workspace):
    _, _, client = workspace

    first = run_ops(
        client, {"key": "p1", "op": "patch", "document": "not a patch"}
    )
    second = run_ops(client, {"key": "p1", "op": "read", "path": "x"})

    assert first[0]["status"] == "malformed"
    assert second[0] == {
        "key": "p1",
        "status": "error",
        "reason": "duplicate key",
    }


def test_undo_reverts_every_file_of_a_patch(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "keep.py").write_text("a\n")
    (tmp_path / "gone.py").write_text("x\n")
    document = patch_document(
        "*** Update File: keep.py",
        "@@",
        "-a",
        "+A",
        "*** Add File: fresh.py",
        "+temp",
        "*** Delete File: gone.py",
    )
    run_ops(client, {"key": "p1", "op": "patch", "document": document})

    results = run_ops(client, {"key": "u1", "op": "undo", "of": "p1"})

    assert results[0]["status"] == "reverted"
    assert (tmp_path / "keep.py").read_text() == "a\n"
    assert not (tmp_path / "fresh.py").exists()
    assert (tmp_path / "gone.py").read_text() == "x\n"


def test_undo_conflicts_when_disk_moved_on(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "file.py").write_text("a\n")
    document = patch_document("*** Update File: file.py", "@@", "-a", "+b")
    run_ops(client, {"key": "p1", "op": "patch", "document": document})
    (tmp_path / "file.py").write_text("c\n")

    results = run_ops(client, {"key": "u1", "op": "undo", "of": "p1"})

    assert results[0]["status"] == "partial"
    assert results[0]["files"][0]["status"] == "conflict"
    assert (tmp_path / "file.py").read_text() == "c\n"
    unknown = run_ops(client, {"key": "u2", "op": "undo", "of": "p9"})
    assert unknown[0]["status"] == "error"


def test_mutations_notify_subscribers_with_changed_paths(workspace):
    tmp_path, server, client = workspace
    events = []

    class Recorder:
        def notify_changes(self, event):
            events.append(event)

    server.subscribe(Recorder())
    document = patch_document("*** Add File: made.py", "+x = 1")

    run_ops(client, {"key": "p1", "op": "patch", "document": document})
    run_ops(client, {"key": "r1", "op": "read", "path": "made.py"})

    assert events == [
        {"changes": [{"path": str(tmp_path / "made.py"), "kind": "created"}]}
    ]


def test_write_through_ledger_makes_own_edits_read_unchanged(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "file.py").write_text("a\n")
    document = patch_document("*** Update File: file.py", "@@", "-a", "+b")

    run_ops(client, {"key": "p1", "op": "patch", "document": document})
    results = run_ops(client, {"key": "r1", "op": "read", "path": "file.py"})

    assert results[0] == {"key": "r1", "status": "unchanged", "path": "file.py"}


def test_invalid_arguments_and_unknown_ops_fail_visibly(workspace):
    _, _, client = workspace

    broken = client.call("fs", "{not json")
    results = run_ops(client, {"key": "z1", "op": "frobnicate"})

    assert "not valid JSON" in json.loads(broken)["error"]
    assert results[0]["status"] == "error"
    assert "unknown op" in results[0]["reason"]
