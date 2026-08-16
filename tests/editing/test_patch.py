import pytest

from clive.editing.patch import apply_update
from clive.editing.patch import parse_document
from clive.editing.patch import PatchError


def wrap(*body_lines):
    parts = ("*** Begin Patch", *body_lines, "*** End Patch", "")
    return "\n".join(parts)


def update_hunks(*body_lines):
    sections = parse_document(wrap("*** Update File: x", *body_lines))
    assert len(sections) == 1
    return sections[0]["hunks"]


def test_parse_document_reads_all_section_kinds():
    document = wrap(
        "*** Update File: pkg/module.py",
        "*** Move to: pkg/renamed.py",
        "@@ def anchor():",
        " context",
        "-old",
        "+new",
        "*** Add File: pkg/new.py",
        "+line one",
        "+line two",
        "*** Delete File: pkg/gone.py",
    )

    sections = parse_document(document)

    assert sections == [
        {
            "action": "update",
            "path": "pkg/module.py",
            "move_to": "pkg/renamed.py",
            "hunks": [
                {
                    "anchor": "def anchor():",
                    "lines": [(" ", "context"), ("-", "old"), ("+", "new")],
                }
            ],
        },
        {
            "action": "add",
            "path": "pkg/new.py",
            "content": "line one\nline two\n",
        },
        {"action": "delete", "path": "pkg/gone.py"},
    ]


@pytest.mark.parametrize(
    ("document", "reason"),
    [
        ("*** End Patch\n", "must start"),
        ("*** Begin Patch\n*** Update File: x\n@@\n a\n", "must end"),
        (wrap("*** Frobnicate File: x"), "unknown marker"),
        (wrap("*** Add File: x", "no plus prefix"), "start with '\\+'"),
        (wrap("*** Update File: x"), "no hunks"),
        (wrap(), "no file sections"),
    ],
)
def test_parse_document_rejects_malformed_documents(document, reason):
    with pytest.raises(PatchError, match=reason):
        parse_document(document)


def test_apply_update_replaces_context_anchored_region():
    hunks = update_hunks("@@", " b", "-c", "+C", " d")

    assert apply_update("a\nb\nc\nd\ne\n", hunks) == "a\nb\nC\nd\ne\n"


def test_apply_update_tolerates_trailing_whitespace_drift():
    hunks = update_hunks("@@", "-old", "+new")

    assert apply_update("old  \nkeep\n", hunks) == "new\nkeep\n"


def test_apply_update_anchor_selects_later_occurrence():
    hunks = update_hunks("@@ def second():", "-    pass", "+    return 2")
    content = "def first():\n    pass\ndef second():\n    pass\n"

    result = apply_update(content, hunks)

    assert result == "def first():\n    pass\ndef second():\n    return 2\n"


def test_apply_update_applies_hunks_top_to_bottom():
    hunks = update_hunks("@@", "-a", "+A", "@@", "-a", "+B")

    assert apply_update("a\nx\na\n", hunks) == "A\nx\nB\n"


def test_apply_update_inserts_after_anchor_without_context():
    hunks = update_hunks("@@ imports", "+import os")

    assert apply_update("imports\nbody\n", hunks) == (
        "imports\nimport os\nbody\n"
    )


def test_apply_update_preserves_missing_final_newline():
    hunks = update_hunks("@@", "-b", "+B")

    assert apply_update("a\nb", hunks) == "a\nB"


def test_apply_update_ignores_end_of_file_marker():
    hunks = update_hunks("@@", " a", "+b", "*** End of File")

    assert apply_update("a\n", hunks) == "a\nb\n"


def test_apply_update_rejects_unlocatable_context():
    hunks = update_hunks("@@", "-absent", "+other")

    with pytest.raises(PatchError, match="context not found"):
        apply_update("a\nb\n", hunks)


def test_apply_update_rejects_missing_anchor():
    hunks = update_hunks("@@ nowhere", "+text")

    with pytest.raises(PatchError, match="anchor not found"):
        apply_update("a\nb\n", hunks)


def test_apply_update_rejects_hunk_without_location():
    hunks = update_hunks("@@", "+floating")

    with pytest.raises(PatchError, match="no context or anchor"):
        apply_update("a\n", hunks)
