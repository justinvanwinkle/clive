import json

import pytest

from clive.tools import BuiltinToolServer
from clive.tools import ToolClient
from clive.undo import UndoManager


@pytest.fixture
def workspace(tmp_path):
    undo_manager = UndoManager(tmp_path / "session" / "undo")
    server = BuiltinToolServer(tmp_path, undo_manager)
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

    assert [tool["name"] for tool in tools] == ["fs", "table"]
    tool = tools[0]
    assert tool["type"] == "function"
    assert tool["name"] == "fs"
    assert tool["strict"] is False
    assert tool["parameters"]["required"] == ["ops"]
    assert "only operations" in tool["description"]
    assert "no parallel operation" in tool["description"]
    assert tools == client.responses_tools()


def test_table_tool_returns_validated_json(workspace):
    _, _, client = workspace
    arguments = {"data": [["Name", "Count"], ["alpha", 2], ["beta", None]]}

    output = json.loads(client.call("table", json.dumps(arguments)))

    assert output == {
        "table": {
            "columns": ["Name", "Count"],
            "rows": [["alpha", 2], ["beta", None]],
        }
    }


def test_table_tool_normalizes_list_of_objects(workspace):
    _, _, client = workspace
    arguments = {
        "data": [
            {"Name": "alpha", "Count": 2},
            {"Name": "beta", "Status": "ready"},
        ]
    }

    output = json.loads(client.call("table", json.dumps(arguments)))

    assert output == {
        "table": {
            "columns": ["Name", "Count", "Status"],
            "rows": [["alpha", 2, None], ["beta", None, "ready"]],
        }
    }


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"data": []},
        {"data": [["Name"], ["a", "extra"]]},
        {"data": [["Name"], [{"nested": "value"}]]},
        {"data": [["Name"], {"Name": "mixed shapes"}]},
    ],
)
def test_table_tool_rejects_malformed_json(workspace, arguments):
    _, _, client = workspace

    output = json.loads(client.call("table", json.dumps(arguments)))

    assert "error" in output


def test_batch_result_explicitly_reports_sequential_execution(workspace):
    _, _, client = workspace

    output = client.call(
        "fs", json.dumps({"ops": [{"key": "r1", "op": "read", "path": "x"}]})
    )

    assert json.loads(output)["execution"] == "sequential"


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


def test_shell_uses_zsh_in_workspace_and_returns_exit_status(workspace):
    tmp_path, _, client = workspace

    result = run_ops(
        client,
        {
            "key": "s1",
            "op": "shell",
            "command": "print -r -- $ZSH_VERSION; pwd; exit 7",
        },
    )[0]

    output_lines = result["output"].splitlines()
    assert result["status"] == "failed"
    assert result["exit_code"] == 7
    assert output_lines[0]
    assert output_lines[1] == str(tmp_path)


def test_shell_changes_are_visible_to_later_batch_operations(workspace):
    _, _, client = workspace

    results = run_ops(
        client,
        {
            "key": "s1",
            "op": "shell",
            "command": "print -r -- generated > generated.txt",
        },
        {"key": "r1", "op": "read", "path": "generated.txt"},
    )

    assert results[0]["status"] == "ok"
    assert results[1]["content"] == "generated\n"


def test_shell_requires_string_command(workspace):
    _, _, client = workspace

    result = run_ops(client, {"key": "s1", "op": "shell", "command": None})[0]

    assert result["status"] == "error"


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


def test_patch_move_rejects_existing_destination_without_data_loss(workspace):
    tmp_path, _, client = workspace
    source = tmp_path / "old.py"
    destination = tmp_path / "new.py"
    source.write_text("source\n")
    destination.write_text("destination\n")
    document = patch_document(
        "*** Update File: old.py",
        "*** Move to: new.py",
        "@@",
        "-source",
        "+updated",
    )

    result = run_ops(client, {"key": "p1", "op": "patch", "document": document})

    assert result[0]["status"] == "failed"
    assert result[0]["files"][0]["reason"] == "move destination exists"
    assert source.read_text() == "source\n"
    assert destination.read_text() == "destination\n"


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

    assert results[0]["status"] == "conflict"
    assert (tmp_path / "file.py").read_text() == "c\n"
    unknown = run_ops(client, {"key": "u2", "op": "undo", "of": "p9"})
    assert unknown[0]["status"] == "error"


def test_undo_preserves_concurrent_edit_outside_reversed_area(workspace):
    tmp_path, _, client = workspace
    path = tmp_path / "file.py"
    path.write_text("first = 1\nsecond = 1\n")
    document = patch_document(
        "*** Update File: file.py", "@@", "-first = 1", "+first = 2"
    )
    run_ops(client, {"key": "p1", "op": "patch", "document": document})
    path.write_text("first = 2\nsecond = 9\n")

    result = run_ops(client, {"key": "u1", "op": "undo", "of": "p1"})

    assert result[0]["status"] == "reverted"
    assert path.read_text() == "first = 1\nsecond = 9\n"


def test_failed_undo_remains_available_after_conflict_is_removed(workspace):
    tmp_path, _, client = workspace
    path = tmp_path / "file.py"
    path.write_text("value = 1\n")
    document = patch_document(
        "*** Update File: file.py", "@@", "-value = 1", "+value = 2"
    )
    run_ops(client, {"key": "p1", "op": "patch", "document": document})
    path.write_text("value = 3\n")

    conflict = run_ops(client, {"key": "u1", "op": "undo", "of": "p1"})
    path.write_text("value = 2\n")
    retry = run_ops(client, {"key": "u2", "op": "undo", "of": "p1"})

    assert conflict[0]["status"] == "conflict"
    assert retry[0]["status"] == "reverted"
    assert path.read_text() == "value = 1\n"


def test_undo_conflicts_on_whitespace_edit_in_reversed_area(workspace):
    tmp_path, _, client = workspace
    path = tmp_path / "file.py"
    path.write_text("value = 1\n")
    document = patch_document(
        "*** Update File: file.py", "@@", "-value = 1", "+value = 2"
    )
    run_ops(client, {"key": "p1", "op": "patch", "document": document})
    path.write_text("value = 2  \n")

    result = run_ops(client, {"key": "u1", "op": "undo", "of": "p1"})

    assert result[0]["status"] == "conflict"
    assert path.read_text() == "value = 2  \n"


def test_undo_history_survives_server_restart(tmp_path):
    undo_directory = tmp_path / "session" / "undo"
    path = tmp_path / "file.py"
    path.write_text("before\n")
    first_manager = UndoManager(undo_directory)
    first_client = ToolClient(BuiltinToolServer(tmp_path, first_manager))
    document = patch_document(
        "*** Update File: file.py", "@@", "-before", "+after"
    )
    run_ops(first_client, {"key": "p1", "op": "patch", "document": document})

    second_manager = UndoManager(undo_directory)
    second_client = ToolClient(BuiltinToolServer(tmp_path, second_manager))
    result = run_ops(second_client, {"key": "u1", "op": "undo", "of": "p1"})

    assert result[0]["status"] == "reverted"
    assert path.read_text() == "before\n"
    assert undo_directory.is_dir()


def test_patch_reports_when_undo_history_was_evicted(tmp_path):
    undo_manager = UndoManager(tmp_path / "session" / "undo", max_bytes=150)
    server = BuiltinToolServer(tmp_path, undo_manager)
    client = ToolClient(server)
    (tmp_path / "file.py").write_text("a\n")
    first = patch_document("*** Update File: file.py", "@@", "-a", "+bb")
    second = patch_document("*** Update File: file.py", "@@", "-bb", "+cccc")

    first_result = run_ops(
        client, {"key": "p1", "op": "patch", "document": first}
    )
    second_result = run_ops(
        client, {"key": "p2", "op": "patch", "document": second}
    )
    old_undo = run_ops(client, {"key": "u1", "op": "undo", "of": "p1"})

    assert first_result[0]["undoable"] is True
    assert second_result[0]["undoable"] is True
    assert old_undo[0]["status"] == "error"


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


@pytest.mark.parametrize("arguments", ["{}", '{"ops":[null]}'])
def test_malformed_tool_arguments_fail_visibly(workspace, arguments):
    _, _, client = workspace

    result = json.loads(client.call("fs", arguments))

    assert "error" in result
