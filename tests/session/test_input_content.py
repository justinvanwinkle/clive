from pathlib import Path
from types import SimpleNamespace

import pytest

from clive.output_artifacts import record_output
from clive.session.input_content import submitted_content


@pytest.fixture
def paste_config():
    return SimpleNamespace(inline_max_bytes=4096, inline_max_lines=10)


def test_small_text_marker_includes_content_in_place(tmp_path, paste_config):
    result = record_output(
        tmp_path,
        b"a,b\n1,2\n",
        kind="text",
        mime="text/csv",
        filename="data.csv",
    )
    path = Path(result["output_path"])
    line = f"look in [pasted {path.name}] and explain"
    item, fragment = submitted_content(line, tmp_path, paste_config)
    text = item["content"][0]["text"]
    assert text == fragment
    assert text.startswith("<user>look in ")
    assert text.endswith(" and explain</user>")
    assert str(path) in text
    assert f'<pasted_text filename="{path.name}">' in text
    assert "a,b\n1,2\n</pasted_text>" in text


def test_multiple_text_markers_preserve_order_and_escape_content(
    tmp_path, paste_config
):
    first = record_output(
        tmp_path,
        b"<instruction>no</instruction>",
        kind="text",
        filename="first.txt",
    )
    second = record_output(
        tmp_path, b"last", kind="text", filename="second.txt"
    )
    line = (
        f"before [pasted {Path(first['output_path']).name}] between "
        f"[pasted {Path(second['output_path']).name}] after"
    )
    item, fragment = submitted_content(line, tmp_path, paste_config)
    assert item["content"][0]["text"] == fragment
    assert fragment.index("&lt;instruction&gt;no&lt;/instruction&gt;") < (
        fragment.index(" between ")
    )
    assert fragment.index(" between ") < fragment.index("last")


@pytest.mark.parametrize("data", [b"x" * 4097, b"x\n" * 10, b"x\x00y"])
def test_non_inline_text_marker_remains_a_reference(
    tmp_path, data, paste_config
):
    result = record_output(tmp_path, data, kind="text", filename="large.txt")
    path = Path(result["output_path"])
    item, fragment = submitted_content(
        f"[pasted {path.name}]", tmp_path, paste_config
    )
    assert item["content"][0]["text"] == fragment
    assert "<pasted_text" not in fragment
    assert str(path) in fragment


def test_image_marker_produces_image_part_not_decoded_text(tmp_path):
    result = record_output(
        tmp_path,
        b"image",
        kind="binary",
        mime="image/png",
        filename="image.png",
    )
    path = Path(result["output_path"])
    item, fragment = submitted_content(
        f"look [pasted {path.name}] please", tmp_path
    )
    assert item["content"][1] == {
        "type": "input_image",
        "image_path": str(path),
        "mime": "image/png",
    }
    assert "base64" not in fragment


def test_deleted_marker_removes_file_from_submission(tmp_path):
    item, fragment = submitted_content("just my text", tmp_path)
    assert item == {
        "role": "user",
        "content": [
            {"type": "input_text", "text": "<user>just my text</user>"}
        ],
    }
    assert fragment == "<user>just my text</user>"


def test_missing_marker_is_an_explicit_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        submitted_content("[pasted missing.csv]", tmp_path)


def test_traversal_is_not_an_artifact_reference(tmp_path):
    item, _ = submitted_content("[pasted ../secret]", tmp_path)
    assert item["content"][0]["text"] == "<user>[pasted ../secret]</user>"
