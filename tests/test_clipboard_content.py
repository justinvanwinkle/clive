from pathlib import Path

import pytest

from clive.clipboard import clipboard_contents
from clive.output_artifacts import read_output_metadata
from clive.session.input_content import submitted_content
from clive.tools.clipboard import PasteTool
from tests.terminal.test_paste import editor_with_paste


def test_uri_clipboard_imports_csv_contents_not_uri_bytes(tmp_path):
    source = tmp_path / "data.csv"
    source.write_bytes(b"name,count\nalpha,3\n")
    contents = clipboard_contents(
        source.as_uri().encode(), "text/uri-list", max_bytes=1024
    )
    assert contents == [
        {
            "data": b"name,count\nalpha,3\n",
            "kind": "text",
            "mime": "text/csv",
            "filename": "data.csv",
        }
    ]


def test_image_is_saved_as_an_image_file_with_declared_type(tmp_path):
    class Clipboard:
        def read(self):
            return b"serialized image", "image/png"

    result = PasteTool(Clipboard(), tmp_path, max_bytes=1024).read()
    path = Path(result["output_path"])
    assert path.suffix == ".png"
    assert path.read_bytes() == b"serialized image"
    assert read_output_metadata(path) == {
        "output_kind": "binary",
        "mime": "image/png",
    }


def test_unknown_clipboard_encoding_is_not_saved_as_a_blob():
    with pytest.raises(ValueError, match="unsupported clipboard"):
        clipboard_contents(b"opaque", "application/x-vendor", max_bytes=1024)


def test_gnome_cut_file_list_is_imported_without_deleting_sources(tmp_path):
    source = tmp_path / "data.csv"
    source.write_text("one,two\n", encoding="utf-8")
    content = clipboard_contents(
        f"cut\n{source.as_uri()}\n".encode(),
        "x-special/gnome-copied-files",
        max_bytes=1024,
    )
    assert content[0]["data"] == b"one,two\n"
    assert source.exists()


def test_selected_directory_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="regular file"):
        clipboard_contents(
            tmp_path.as_uri().encode(), "text/uri-list", max_bytes=1024
        )


def test_csv_paste_matches_user_example_and_resolves_on_submit(tmp_path):
    source = tmp_path / "data.csv"
    source.write_bytes(b"name,count\nalpha,3\n")

    class Clipboard:
        def read(self):
            return source.as_uri().encode(), "text/uri-list"

    command = PasteTool(Clipboard(), tmp_path, max_bytes=1024)
    editor, renderer = editor_with_paste(command)
    prefix = "hey I need you to look in this file "
    editor._handle_key(prefix, object())
    editor._handle_key("\x16", object())
    editor._handle_key(" and see if you can explain it", object())
    paths = list((tmp_path / "command_outputs").glob("*_data.csv"))
    assert len(paths) == 1
    expected = (
        prefix + f"[pasted {paths[0].name}] and see if you can explain it"
    )
    assert renderer.renders[-1][0] == expected
    assert renderer.messages == []
    assert str(tmp_path) not in expected
    assert not renderer.submitted
    source.write_bytes(b"changed after paste")
    submission = editor._handle_key("\r", object())
    item, _ = submitted_content(submission.text, tmp_path)
    assert str(paths[0]) in item["content"][0]["text"]
    assert paths[0].read_bytes() == b"name,count\nalpha,3\n"


def test_multiple_files_with_same_name_have_distinct_markers(tmp_path):
    first = tmp_path / "a" / "data.csv"
    second = tmp_path / "b" / "data.csv"
    for path in (first, second):
        path.parent.mkdir()
        path.write_text("one,two\n", encoding="utf-8")

    class Clipboard:
        def read(self):
            return (
                f"{first.as_uri()}\n{second.as_uri()}".encode(),
                "text/uri-list",
            )

    editor, renderer = editor_with_paste(
        PasteTool(Clipboard(), tmp_path, max_bytes=1024)
    )
    editor._handle_key("\x16", object())
    text = renderer.renders[-1][0]
    assert text.count("[pasted ") == 2
    paths = list((tmp_path / "command_outputs").glob("*_data.csv"))
    assert len(paths) == 2
    assert all(path.name in text for path in paths)
