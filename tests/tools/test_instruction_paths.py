from clive.editing.undo import UndoManager
from clive.tools.arguments import split_tool_input
from clive.tools.server import ToolClient
from tests.tool_server import make_builtin_server


def filesystem(root):
    return ToolClient(
        make_builtin_server(
            root,
            UndoManager(root / "undo"),
            root,
            max_shell_output_bytes=500000,
        )
    ).find_tool("fs")


def test_read_glob_discovers_only_matched_file_scopes(tmp_path):
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "a.py").write_text("pass")
    sibling = tmp_path / "other"
    sibling.mkdir()
    (sibling / "b.txt").write_text("text")
    tool = filesystem(tmp_path)
    request = split_tool_input(
        tmp_path, ops=[{"op": "read", "path": "**/*.py"}]
    )
    assert tool.from_dict(*request).instruction_directories() == (package,)


def test_patch_paths_include_move_destination_without_applying(tmp_path):
    tool = filesystem(tmp_path)
    document = (
        "*** Begin Patch\n*** Update File: a/file.py\n"
        "*** Move to: b/file.py\n@@\n-old\n+new\n*** End Patch"
    )
    request = split_tool_input(
        tmp_path, ops=[{"op": "patch", "document": document}]
    )
    assert set(tool.from_dict(*request).instruction_directories()) == {
        tmp_path / "a",
        tmp_path / "b",
    }
    assert not (tmp_path / "a").exists()
    assert not (tmp_path / "b").exists()


def test_undo_paths_are_available_without_consuming_record(tmp_path):
    undo = UndoManager(tmp_path / "undo")
    target = tmp_path / "pkg" / "file.py"
    undo.remember("edit", [(target, None, "new")])
    assert undo.paths("edit") == (target,)
    assert undo.paths("edit") == (target,)
    assert undo.keys() == {"edit"}
