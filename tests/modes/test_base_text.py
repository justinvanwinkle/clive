import pytest

from clive.editing.undo import read_editable_text
from clive.editing.undo import UndoManager
from clive.modes.base_text import BaseTextMode


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"start_line": 0}, "start_line must be a positive integer"),
        ({"start_line": True}, "start_line must be a positive integer"),
        ({"end_line": False}, "end_line must be a positive integer"),
        ({"line_numbers": 0}, "line_numbers must be a boolean"),
        (
            {"start_line": 2, "end_line": 1},
            "end_line must not precede start_line",
        ),
    ],
)
def test_read_rejects_invalid_selection_without_writing_artifacts(
    tmp_path, options, reason
):
    session = tmp_path / "session"
    mode = BaseTextMode(
        tmp_path, UndoManager(session / "undo"), session, (), max_read_bytes=100
    )
    (tmp_path / "file.txt").write_text("first\nsecond\n")

    result = mode.read("read", "file.txt", **options)

    assert result == {"key": "read", "status": "error", "reason": reason}
    assert not (session / "read_outputs").exists()


@pytest.mark.parametrize(
    ("content", "expected"),
    [(b"hello\r\n", "hello\r\n"), (b"", ""), (b"\xff", None), (None, None)],
    ids=["crlf", "empty", "invalid-utf8", "missing"],
)
def test_editable_text_reader_preserves_bytes_or_reports_unavailable(
    tmp_path, content, expected
):
    path = tmp_path / "file.txt"
    if content is not None:
        path.write_bytes(content)

    assert read_editable_text(path) == expected
    assert read_editable_text(tmp_path) is None
