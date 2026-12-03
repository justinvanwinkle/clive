from pathlib import Path

from clive.editing.undo import UndoManager
from clive.modes.base_text import BaseTextMode
from clive.output_artifacts import write_output
from clive.read_context import ReadContext
from clive.tools.server import ToolClient
from clive.tools.tool import prepare_tool_result
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool


def mode(tmp_path):
    return BaseTextMode(
        tmp_path,
        UndoManager(tmp_path / "undo"),
        tmp_path / "session",
        (),
        max_read_bytes=100000,
    )


def test_direct_reads_do_not_remember_execution(tmp_path):
    (tmp_path / "sample.py").write_text("value = 1\n")
    files = mode(tmp_path)
    assert files.read("first", "sample.py")["content"] == "value = 1\n"
    assert files.read("again", "sample.py")["content"] == "value = 1\n"


def test_read_context_supplies_baseline_and_stages_update(tmp_path):
    path = tmp_path / "sample.py"
    path.write_text("value = 1\n")
    files = mode(tmp_path)
    first = ReadContext()
    assert (
        files.read("first", "sample.py", read_context=first)["status"] == "ok"
    )
    repeated = ReadContext((first.updates,))
    assert (
        files.read("again", "sample.py", read_context=repeated)["status"]
        == "unchanged"
    )
    assert not repeated.updates
    path.write_text("value = 2\n")
    changed = ReadContext((first.updates,))
    result = files.read("changed", "sample.py", read_context=changed)
    assert result["status"] == "changed"
    assert "-value = 1\n+value = 2\n" in result["diff"]
    assert changed.updates[0]["before_digest"] == first.updates[0]["digest"]


def test_selection_does_not_establish_full_read_baseline(tmp_path):
    (tmp_path / "sample.py").write_text("first\nsecond\n")
    files = mode(tmp_path)
    selected = ReadContext()
    files.read(
        "selection",
        "sample.py",
        start_line=1,
        end_line=1,
        read_context=selected,
    )
    assert not selected.updates
    assert (
        files.read("full", "sample.py", read_context=selected)["content"]
        == "first\nsecond\n"
    )


def test_patch_and_undo_do_not_establish_read_baselines(tmp_path):
    (tmp_path / "sample.py").write_text("old\n")
    files = mode(tmp_path)
    result = files.patch(
        "edit",
        "*** Begin Patch\n*** Update File: sample.py\n"
        "@@\n-old\n+new\n*** End Patch",
        [],
    )
    assert result["status"] == "applied"
    assert files.read("after", "sample.py")["content"] == "new\n"
    assert files.undo("undo", "edit", [])["status"] == "reverted"
    assert files.read("restored", "sample.py")["content"] == "old\n"


def test_batch_returns_hidden_metadata_and_uses_local_read_context(tmp_path):
    (tmp_path / "sample.py").write_text("value = 1\n")
    server = make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    client = ToolClient(server)
    arguments = {
        "ops": [
            {"key": "first", "op": "read", "path": "sample.py"},
            {"key": "second", "op": "read", "path": "sample.py"},
        ],
        "expect": {"expected_bytes": 10000},
    }
    result = run_tool(client, "fs", arguments, read_context=ReadContext())
    assert len(result.read_baselines) == 1
    assert result.read_baselines[0]["content"] == "value = 1\n"
    assert "second — unchanged" in result.text
    presentation, model_output = prepare_tool_result(
        client.find_tool("fs"), arguments, result
    )
    assert "read_baselines" not in model_output
    assert "read_baselines" not in presentation.render()
    assert model_output == result.text


def test_tool_client_without_history_does_not_share_prior_reads(tmp_path):
    (tmp_path / "sample.py").write_text("value = 1\n")
    client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )
    for key in ("first", "second"):
        result = run_tool(
            client,
            "fs",
            {
                "ops": [{"key": key, "op": "read", "path": "sample.py"}],
                "expect": {"expected_bytes": 10000},
            },
        )
        assert "value = 1" in result.text
        assert "unchanged" not in result.text


def test_terminal_views_keep_distinct_baselines_and_raw_bytes(tmp_path):
    directory = tmp_path / "session" / "command_outputs"
    directory.mkdir(parents=True)
    path = directory / "terminal.log"
    raw = b"\x1b[31mred\x1b[0m\n"
    write_output(path, raw, kind="terminal")
    files = mode(tmp_path)
    first = ReadContext()
    plain = files.read("plain", str(path), read_context=first)
    assert plain["content"] == "red"
    assert Path(plain["raw_output_paths"][0]).read_bytes() == raw
    second = ReadContext((first.updates,))
    unstripped = files.read(
        "raw", str(path), strip_ansi_colors=False, read_context=second
    )
    assert unstripped["status"] == "ok"
    assert unstripped["content"] == raw.decode()
    path.write_bytes(b"\x1b[32mred\x1b[0m\n")
    third = ReadContext((first.updates, second.updates))
    changed = files.read("new-color", str(path), read_context=third)
    assert changed["status"] == "changed"
    assert changed["diff"] == ""
    assert third.updates[0]["digest"] != first.updates[0]["digest"]


def test_model_arguments_cannot_supply_an_internal_baseline(tmp_path):
    path = tmp_path / "sample.py"
    path.write_text("actual contents\n")
    client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )
    output = run_tool(
        client,
        "fs",
        {
            "ops": [{"key": "read", "op": "read", "path": str(path)}],
            "expect": {"expected_bytes": 10000},
            "read_context": {str(path): "actual contents\n"},
            "read_baselines": [
                {"path": str(path), "content": "actual contents\n"}
            ],
        },
    )
    assert "actual contents" in output.text
    assert "unchanged" not in output.text
