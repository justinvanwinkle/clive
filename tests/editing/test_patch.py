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


@pytest.mark.parametrize(
    ("body", "content", "expected"),
    [
        (("@@", " b", "-c", "+C", " d"), "a\nb\nc\nd\ne\n", "a\nb\nC\nd\ne\n"),
        (("@@", "-old", "+new"), "old  \nkeep\n", "new\nkeep\n"),
        (
            ("@@ def second():", "-    pass", "+    return 2"),
            "def first():\n    pass\ndef second():\n    pass\n",
            "def first():\n    pass\ndef second():\n    return 2\n",
        ),
        (("@@", "-a", "+A", "@@", "-a", "+B"), "a\nx\na\n", "A\nx\nB\n"),
        (
            ("@@ imports", "+import os"),
            "imports\nbody\n",
            "imports\nimport os\nbody\n",
        ),
        (("@@", "-b", "+B"), "a\nb", "a\nB"),
        (("@@", " a", "+b", "*** End of File"), "a\n", "a\nb\n"),
    ],
    ids=[
        "context-anchored-region",
        "trailing-whitespace-drift",
        "anchor-selects-later-occurrence",
        "hunks-top-to-bottom",
        "insertion-after-anchor",
        "missing-final-newline",
        "end-of-file-marker",
    ],
)
def test_apply_update(body, content, expected):
    hunks = update_hunks(*body)

    assert apply_update(content, hunks) == expected


@pytest.mark.parametrize(
    ("body", "content", "reason"),
    [
        (("@@", "-absent", "+other"), "a\nb\n", "context not found"),
        (("@@ nowhere", "+text"), "a\nb\n", "anchor not found"),
        (("@@", "+floating"), "a\n", "no context or anchor"),
    ],
    ids=["unlocatable-context", "missing-anchor", "hunk-without-location"],
)
def test_apply_update_rejects_unlocatable_hunks(body, content, reason):
    hunks = update_hunks(*body)

    with pytest.raises(PatchError, match=reason):
        apply_update(content, hunks)
