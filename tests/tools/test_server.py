import json
import sys
import threading
from pathlib import Path

import pytest

from clive.editing.undo import UndoManager
from clive.modes.python import DEFAULT_REQUEST_TIMEOUT_SECONDS
from clive.modes.python import PythonMode
from clive.tools.server import BuiltinToolServer
from clive.tools.server import ToolClient
from clive.tools.shell import DEFAULT_SHELL_TIMEOUT_SECONDS
from clive.tools.shell import ShellCancellation


def make_server(root, undo_manager, output_directory=None, **options):
    """The shell timeout is stated once; no test depends on it."""
    options.setdefault("shell_timeout_seconds", DEFAULT_SHELL_TIMEOUT_SECONDS)
    if output_directory is None:
        output_directory = root
    return BuiltinToolServer(root, undo_manager, output_directory, **options)


def make_python_mode(root, command):
    return PythonMode(
        root, command, request_timeout_seconds=DEFAULT_REQUEST_TIMEOUT_SECONDS
    )


FAKE_LSP_SERVER = Path(__file__).parents[1] / "modes" / "fake_lsp_server.py"


@pytest.fixture
def workspace(tmp_path):
    undo_manager = UndoManager(tmp_path / "session" / "undo")
    server = make_server(tmp_path, undo_manager)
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

    assert [tool["name"] for tool in tools] == ["fs", "read_screen", "tty_info"]
    tool = tools[0]
    assert tool["type"] == "function"
    assert tool["name"] == "fs"
    assert tool["strict"] is False
    assert tool["parameters"]["required"] == ["ops"]
    assert "only operations" in tool["description"]
    assert "no parallel operation" in tool["description"]
    assert "unique across the whole session" in tool["description"]
    assert tools == client.responses_tools()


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


def test_read_ledger_identifies_a_file_across_path_spellings(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "sub").mkdir()
    (tmp_path / "notes.txt").write_text("alpha\n")

    first = run_ops(
        client, {"key": "r1", "op": "read", "path": "sub/../notes.txt"}
    )
    second = run_ops(client, {"key": "r2", "op": "read", "path": "notes.txt"})

    assert first[0]["status"] == "ok"
    assert second[0]["status"] == "unchanged"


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


def test_shell_can_explicitly_use_zsh_and_returns_exit_status(workspace):
    tmp_path, _, client = workspace

    result = run_ops(
        client,
        {
            "key": "s1",
            "op": "shell",
            "command": ["zsh", "-c", "print -r -- $ZSH_VERSION; pwd; exit 7"],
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
            "command": ["zsh", "-c", "print -r -- generated > generated.txt"],
        },
        {"key": "r1", "op": "read", "path": "generated.txt"},
    )

    assert results[0]["status"] == "ok"
    assert results[1]["content"] == "generated\n"


def test_shell_command_times_out_with_partial_output(tmp_path):
    server = make_server(
        tmp_path,
        UndoManager(tmp_path / "session" / "undo"),
        shell_timeout_seconds=0.2,
    )
    client = ToolClient(server)

    result = run_ops(
        client,
        {
            "key": "s1",
            "op": "shell",
            "command": ["zsh", "-c", "print -r -- early; sleep 5"],
        },
    )[0]

    assert result["status"] == "timeout"
    assert "0.2" in result["reason"]
    assert "early" in result["output"]


def test_shell_command_can_be_interrupted_and_stops_the_batch(workspace):
    _, _, client = workspace
    cancel = ShellCancellation()
    result = []

    def call():
        output = client.call(
            "fs",
            json.dumps({
                "ops": [
                    {"key": "s1", "op": "shell", "command": ["sleep", "60"]},
                    {"key": "s2", "op": "shell", "command": ["false"]},
                ]
            }),
            cancel=cancel,
        )
        result.extend(json.loads(output)["results"])

    thread = threading.Thread(target=call)
    thread.start()
    cancel.cancel()
    thread.join(timeout=2)

    assert not thread.is_alive()
    assert result == [
        {
            "key": "s1",
            "status": "interrupted",
            "output": "",
            "truncated": False,
            "output_path": result[0]["output_path"],
            "displayed_bytes": 0,
            "max_output_bytes": 200_000,
        }
    ]


def test_shell_output_is_truncated_with_a_visible_marker(tmp_path):
    server = make_server(
        tmp_path,
        UndoManager(tmp_path / "session" / "undo"),
        max_shell_output_bytes=100,
    )
    client = ToolClient(server)

    result = run_ops(
        client,
        {
            "key": "s1",
            "op": "shell",
            "command": ["zsh", "-c", "head -c 1000 /dev/zero | tr '\\0' 'x'"],
        },
    )[0]

    assert result["status"] == "ok"
    assert result["truncated"] is True
    assert result["output"].startswith("x" * 100)
    assert "[output truncated at 100 bytes]" in result["output"]


def test_shell_requires_string_argument_list(workspace):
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
    assert results[0]["diff"] == "".join(
        file["diff"] for file in results[0]["files"]
    )
    assert "--- keep.py\n+++ keep.py\n" in results[0]["diff"]
    assert "--- /dev/null\n+++ fresh.py\n" in results[0]["diff"]
    assert "--- gone.py\n+++ /dev/null\n" in results[0]["diff"]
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
    assert "--- good.py\n+++ good.py\n" in results[0]["diff"]
    assert "missing.py" not in results[0]["diff"]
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
    assert results[0]["files"][0]["diff"].startswith("--- old.py\n+++ new.py\n")
    assert not (tmp_path / "old.py").exists()
    assert (tmp_path / "new.py").read_text() == "value = 2\n"


def test_patch_move_without_content_change_still_reports_diff(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "old.py").write_text("value = 1\n")
    document = patch_document(
        "*** Update File: old.py",
        "*** Move to: new.py",
        "@@",
        "-value = 1",
        "+value = 1",
    )

    result = run_ops(
        client, {"key": "p1", "op": "patch", "document": document}
    )[0]

    assert result["diff"] == "--- old.py\n+++ new.py\n"


def test_patch_diff_marks_missing_final_newlines(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "file.txt").write_text("before")
    document = patch_document(
        "*** Update File: file.txt", "@@", "-before", "+after"
    )

    result = run_ops(
        client, {"key": "p1", "op": "patch", "document": document}
    )[0]

    assert result["diff"].count("\\ No newline at end of file") == 2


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
    assert "--- keep.py\n+++ keep.py\n" in results[0]["diff"]
    assert "--- fresh.py\n+++ /dev/null\n" in results[0]["diff"]
    assert "--- /dev/null\n+++ gone.py\n" in results[0]["diff"]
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
    first_client = ToolClient(make_server(tmp_path, first_manager))
    document = patch_document(
        "*** Update File: file.py", "@@", "-before", "+after"
    )
    run_ops(first_client, {"key": "p1", "op": "patch", "document": document})

    second_manager = UndoManager(undo_directory)
    second_client = ToolClient(make_server(tmp_path, second_manager))
    result = run_ops(second_client, {"key": "u1", "op": "undo", "of": "p1"})

    assert result[0]["status"] == "reverted"
    assert path.read_text() == "before\n"
    assert undo_directory.is_dir()


def test_patch_reports_when_undo_history_was_evicted(tmp_path):
    undo_manager = UndoManager(tmp_path / "session" / "undo", max_bytes=150)
    server = make_server(tmp_path, undo_manager)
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


def test_diagnostics_for_missing_file_reports_missing(tmp_path):
    server = make_server(tmp_path, UndoManager(tmp_path / "session" / "undo"))
    server.subscribe(make_python_mode(tmp_path, ["clive-no-such-binary"]))
    client = ToolClient(server)

    result = run_ops(
        client, {"key": "d1", "op": "diagnostics", "path": "absent.py"}
    )

    assert result[0] == {"key": "d1", "status": "missing", "path": "absent.py"}


def test_diagnostics_with_unstartable_server_is_an_error_result(tmp_path):
    server = make_server(tmp_path, UndoManager(tmp_path / "session" / "undo"))
    server.subscribe(make_python_mode(tmp_path, ["clive-no-such-binary"]))
    client = ToolClient(server)
    (tmp_path / "file.py").write_text("x = 1\n")

    result = run_ops(
        client, {"key": "d1", "op": "diagnostics", "path": "file.py"}
    )

    assert result[0]["status"] == "error"
    assert "clive-no-such-binary" in result[0]["reason"]


def test_python_patch_applies_when_language_server_cannot_start(tmp_path):
    server = make_server(tmp_path, UndoManager(tmp_path / "session" / "undo"))
    server.subscribe(make_python_mode(tmp_path, ["clive-no-such-binary"]))
    client = ToolClient(server)
    document = patch_document("*** Add File: made.py", "+x = 1")

    result = run_ops(client, {"key": "p1", "op": "patch", "document": document})

    assert result[0]["status"] == "applied"
    assert (tmp_path / "made.py").read_text() == "x = 1\n"
    assert "clive-no-such-binary" in result[0]["diagnostics_error"]


def test_unexpected_os_error_fails_section_and_batch_continues(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "blocker").write_text("i am a file\n")
    (tmp_path / "readable.txt").write_text("still served\n")
    document = patch_document("*** Add File: blocker/child.py", "+x = 1")

    results = run_ops(
        client,
        {"key": "p1", "op": "patch", "document": document},
        {"key": "r1", "op": "read", "path": "readable.txt"},
    )

    assert results[0]["status"] == "failed"
    assert "Error" in results[0]["files"][0]["reason"]
    assert results[1]["status"] == "ok"
    assert results[1]["content"] == "still served\n"


def test_patch_journals_successful_sections_after_os_error(workspace):
    tmp_path, _, client = workspace
    (tmp_path / "blocker").write_text("i am a file\n")
    document = patch_document(
        "*** Add File: before.py",
        "+before = True",
        "*** Add File: blocker/child.py",
        "+never = True",
        "*** Add File: after.py",
        "+after = True",
    )

    result = run_ops(
        client, {"key": "p1", "op": "patch", "document": document}
    )[0]
    undo = run_ops(client, {"key": "u1", "op": "undo", "of": "p1"})[0]

    assert result["status"] == "partial"
    assert [file["status"] for file in result["files"]] == [
        "applied",
        "failed",
        "applied",
    ]
    assert result["undoable"] is True
    assert undo["status"] == "reverted"
    assert not (tmp_path / "before.py").exists()
    assert not (tmp_path / "after.py").exists()


def test_python_patch_survives_a_language_server_crash(tmp_path):
    server = make_server(tmp_path, UndoManager(tmp_path / "session" / "undo"))
    command = [
        sys.executable,
        str(FAKE_LSP_SERVER),
        str(tmp_path / "journal.jsonl"),
        "crash",
    ]
    server.subscribe(make_python_mode(tmp_path, command))
    client = ToolClient(server)
    document = patch_document("*** Add File: made.py", "+x = 1")

    result = run_ops(client, {"key": "p1", "op": "patch", "document": document})

    assert result[0]["status"] == "applied"
    assert (tmp_path / "made.py").read_text() == "x = 1\n"
    assert "stopped" in result[0]["diagnostics_error"]


def test_key_reuse_across_server_restart_is_reported_not_raised(tmp_path):
    undo_directory = tmp_path / "session" / "undo"
    (tmp_path / "file.py").write_text("a\n")
    document = patch_document("*** Update File: file.py", "@@", "-a", "+b")
    first_client = ToolClient(
        make_server(tmp_path, UndoManager(undo_directory))
    )
    run_ops(first_client, {"key": "p1", "op": "patch", "document": document})

    second_client = ToolClient(
        make_server(tmp_path, UndoManager(undo_directory))
    )
    reuse = patch_document("*** Update File: file.py", "@@", "-b", "+c")
    result = run_ops(
        second_client, {"key": "p1", "op": "patch", "document": reuse}
    )

    assert result[0] == {
        "key": "p1",
        "status": "error",
        "reason": "duplicate key",
    }
    assert (tmp_path / "file.py").read_text() == "b\n"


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
