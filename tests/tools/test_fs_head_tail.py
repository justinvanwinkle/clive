from pathlib import Path

import pytest

from clive.editing.undo import UndoManager
from clive.modes.base_text import BaseTextMode
from clive.output_artifacts import write_output
from clive.read_context import ReadContext
from clive.tools.server import ToolClient
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool


def mode(tmp_path, *, max_read_bytes=100000):
    return BaseTextMode(
        tmp_path,
        UndoManager(tmp_path / "undo"),
        tmp_path / "session",
        (),
        max_read_bytes=max_read_bytes,
    )


@pytest.mark.parametrize(
    ("selection", "expected", "excluded", "first", "last"),
    [
        ({"head": 2}, "alpha\nbeta", "gamma", 1, 2),
        ({"tail": 2}, "beta\ngamma", "alpha", 2, 3),
    ],
)
@pytest.mark.parametrize("final_newline", [False, True])
def test_head_tail_select_lines_without_prior_file_count(
    tmp_path, selection, expected, excluded, first, last, final_newline
):
    content = "alpha\nbeta\ngamma" + ("\n" if final_newline else "")
    (tmp_path / "sample.txt").write_text(content)
    result = mode(tmp_path).read("selection", "sample.txt", **selection)
    assert result["status"] == "ok"
    assert expected in result["content"]
    assert excluded not in result["content"]
    assert result["context_files"] == [
        {"path": "sample.txt", "start_line": first, "end_line": last}
    ]
    assert Path(result["output_path"]).read_text() == result["content"]


@pytest.mark.parametrize(
    ("selection", "numbered", "excluded"),
    [({"head": 1}, "1 | alpha", "beta"), ({"tail": 1}, "3 | gamma", "alpha")],
)
def test_head_tail_keep_original_line_numbers(
    tmp_path, selection, numbered, excluded
):
    (tmp_path / "sample.txt").write_text("alpha\nbeta\ngamma\n")
    result = mode(tmp_path).read(
        "numbered", "sample.txt", line_numbers=True, **selection
    )
    assert result["status"] == "ok"
    assert numbered in result["content"]
    assert excluded not in result["content"]


@pytest.mark.parametrize("selection", [{"head": 20}, {"tail": 20}])
@pytest.mark.parametrize("content", ["", "only", "only\n", "one\ntwo\n"])
def test_head_tail_allow_empty_and_short_files_without_full_read_baseline(
    tmp_path, selection, content
):
    (tmp_path / "sample.txt").write_text(content)
    files = mode(tmp_path)
    read_context = ReadContext()
    result = files.read(
        "selection", "sample.txt", read_context=read_context, **selection
    )
    assert result["status"] == "ok"
    for line in content.splitlines():
        assert line in result["content"]
    assert not read_context.updates
    full = files.read("full", "sample.txt", read_context=read_context)
    assert full["status"] == "ok"
    assert full["content"] == content


@pytest.mark.parametrize(
    ("selection", "included", "excluded", "ranges"),
    [
        (
            {"head": 1},
            ["first-a", "first-b"],
            ["last-a", "last-b"],
            [(1, 1), (1, 1)],
        ),
        (
            {"tail": 1},
            ["last-a", "last-b"],
            ["first-a", "first-b"],
            [(3, 3), (2, 2)],
        ),
    ],
)
def test_head_tail_apply_selection_independently_to_each_glob_match(
    tmp_path, selection, included, excluded, ranges
):
    (tmp_path / "a.txt").write_text("first-a\nmiddle-a\nlast-a\n")
    (tmp_path / "b.txt").write_text("first-b\nlast-b\n")
    result = mode(tmp_path).read("glob", "*.txt", **selection)
    assert result["status"] == "ok"
    for text in included:
        assert text in result["content"]
    for text in excluded:
        assert text not in result["content"]
    assert result["context_files"] == [
        {"path": filename, "start_line": first, "end_line": last}
        for filename, (first, last) in zip(
            ("a.txt", "b.txt"), ranges, strict=True
        )
    ]


@pytest.mark.parametrize(
    ("selection", "content"),
    [
        ({"head": 1}, "tiny\n" + "x" * 10000 + "\n"),
        ({"tail": 1}, "x" * 10000 + "\ntiny\n"),
    ],
)
def test_head_tail_limit_selected_content_instead_of_whole_file(
    tmp_path, selection, content
):
    (tmp_path / "large.txt").write_text(content)
    result = mode(tmp_path, max_read_bytes=10).read(
        "small-selection", "large.txt", **selection
    )
    assert result["status"] == "ok"
    assert "tiny" in result["content"]
    assert "xxxx" not in result["content"]


@pytest.mark.parametrize("selection", [{"head": 1}, {"tail": 1}])
def test_head_tail_enforce_accumulated_selection_limit(tmp_path, selection):
    for filename in ("a.txt", "b.txt"):
        (tmp_path / filename).write_text("sixsix\n")
    files = mode(tmp_path, max_read_bytes=10)
    result = files.read("too-large", "*.txt", **selection)
    assert result["status"] == "too_large"
    assert not (tmp_path / "session" / "read_outputs").exists()


@pytest.mark.parametrize("option", ["head", "tail"])
@pytest.mark.parametrize("value", [True, False, 0, -1, 1.5, "2"])
def test_invalid_head_tail_counts_fail_before_read_artifact(
    tmp_path, option, value
):
    (tmp_path / "sample.txt").write_text("content\n")
    files = mode(tmp_path)
    read_context = ReadContext()
    result = files.read(
        "invalid", "sample.txt", read_context=read_context, **{option: value}
    )
    assert result["status"] == "error"
    assert option in result["reason"]
    assert not read_context.updates
    assert not (tmp_path / "session" / "read_outputs").exists()


@pytest.mark.parametrize(
    "selection",
    [
        {"head": 1, "tail": 1},
        {"head": 1, "start_line": 1},
        {"head": 1, "end_line": 2},
        {"tail": 1, "start_line": 1},
        {"tail": 1, "end_line": 2},
    ],
)
def test_conflicting_line_selectors_fail_before_read_artifact(
    tmp_path, selection
):
    (tmp_path / "sample.txt").write_text("content\n")
    result = mode(tmp_path).read("conflict", "sample.txt", **selection)
    assert result["status"] == "error"
    assert not (tmp_path / "session" / "read_outputs").exists()


@pytest.mark.parametrize(
    ("selection", "selected", "excluded", "line"),
    [
        ({"head": 1}, "1 | first", "third", 1),
        ({"tail": 1}, "3 | third", "first", 3),
    ],
)
def test_terminal_head_tail_select_rendered_lines_and_snapshot_original_bytes(
    tmp_path, selection, selected, excluded, line
):
    directory = tmp_path / "session" / "command_outputs"
    directory.mkdir(parents=True)
    path = directory / "terminal.log"
    raw = b"stale\r\x1b[31mfirst\x1b[0m\nsecond\nthird\n"
    write_output(path, raw, kind="terminal")
    result = mode(tmp_path).read(
        "terminal", str(path), line_numbers=True, **selection
    )
    assert result["status"] == "ok"
    assert selected in result["content"]
    assert excluded not in result["content"]
    assert "stale" not in result["content"]
    assert result["context_files"][0]["start_line"] == line
    assert Path(result["raw_output_paths"][0]).read_bytes() == raw


@pytest.mark.parametrize(
    ("selection", "included", "excluded"),
    [({"head": 1}, "first", "last"), ({"tail": 1}, "last", "first")],
)
def test_tool_client_dispatches_head_tail_and_exposes_count_schema(
    tmp_path, selection, included, excluded
):
    (tmp_path / "sample.txt").write_text("first\nlast\n")
    client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )
    definition = next(
        tool for tool in client.responses_tools() if tool["name"] == "fs"
    )
    properties = definition["parameters"]["properties"]["ops"]["items"][
        "properties"
    ]
    for option in ("head", "tail"):
        assert properties[option]["type"] == "integer"
        assert properties[option]["minimum"] == 1
    output = run_tool(
        client,
        "fs",
        {
            "ops": [
                {
                    "key": "selection",
                    "op": "read",
                    "path": "sample.txt",
                    **selection,
                }
            ],
            "expect": {"expected_bytes": 10000},
        },
    )
    assert not output.failed
    assert included in output.text
    assert excluded not in output.text
    assert not output.read_baselines
