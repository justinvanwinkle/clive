"""Render standard unified diffs for a terminal."""

import re

from clive.constants import CYAN
from clive.constants import UNIFIED_DIFF_NULL_PATH
from clive.terminal.table import wrap_display

ADDED = "38;2;152;195;121;48;2;29;49;35"
LIGHT_GREY = "38;2;180;180;180"
MUTED = "38;2;120;120;120"
REMOVED = "38;2;224;108;117;48;2;55;31;35"

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def render_unified_diff(document, *, max_width, color=True):
    files = _parse_unified_diff(document)
    return "\n\n".join(
        _render_file(file, max_width=max_width, color=color) for file in files
    )


def _parse_unified_diff(document):
    lines = document.splitlines()
    files = []
    index = 0
    while index < len(lines):
        if not lines[index].startswith("--- "):
            index += 1
            continue
        if index + 1 >= len(lines) or not lines[index + 1].startswith("+++ "):
            message = "unified diff file header lacks a +++ line"
            raise ValueError(message)
        file = {
            "old_path": lines[index][4:],
            "new_path": lines[index + 1][4:],
            "rows": [],
            "additions": 0,
            "deletions": 0,
        }
        index += 2
        while index < len(lines) and not lines[index].startswith("--- "):
            if not lines[index].startswith("@@ "):
                index += 1
                continue
            index = _parse_hunk(lines, index, file)
        files.append(file)
    return files


def _parse_hunk(lines, index, file):
    header = lines[index]
    match = _HUNK_HEADER.match(header)
    if match is None:
        message = f"invalid unified diff hunk header: {header!r}"
        raise ValueError(message)
    old_line = int(match[1])
    old_remaining = int(match[2] or 1)
    new_line = int(match[3])
    new_remaining = int(match[4] or 1)
    file["rows"].append({"kind": "hunk", "text": header})
    index += 1
    while old_remaining or new_remaining:
        if index >= len(lines):
            message = "unified diff hunk ended early"
            raise ValueError(message)
        line = lines[index]
        if line.startswith("\\ No newline"):
            file["rows"].append({"kind": "meta", "text": line})
            index += 1
            continue
        kind = line[:1]
        text = line[1:]
        if kind == " ":
            _append_row(file, "context", old_line, new_line, text)
            old_line += 1
            new_line += 1
            old_remaining -= 1
            new_remaining -= 1
        elif kind == "-":
            _append_row(file, "removed", old_line, None, text)
            file["deletions"] += 1
            old_line += 1
            old_remaining -= 1
        elif kind == "+":
            _append_row(file, "added", None, new_line, text)
            file["additions"] += 1
            new_line += 1
            new_remaining -= 1
        else:
            message = f"invalid unified diff line: {line!r}"
            raise ValueError(message)
        index += 1
    return index


def _append_row(file, kind, old_line, new_line, text):
    file["rows"].append({
        "kind": kind,
        "old_line": old_line,
        "new_line": new_line,
        "text": text,
    })


def _render_file(file, *, max_width, color):
    title = _file_title(file)
    counts = f"+{file['additions']} -{file['deletions']}"
    header = (
        f"{_style(title[0], LIGHT_GREY, color)}"
        f"{_style(title[1], CYAN, color)}  "
        f"{_style(counts, MUTED, color)}"
    )
    if file["new_path"] == UNIFIED_DIFF_NULL_PATH:
        return header
    numbered = [row for row in file["rows"] if "old_line" in row]
    largest_line = max(
        (
            line
            for row in numbered
            for line in (row["old_line"], row["new_line"])
            if line is not None
        ),
        default=1,
    )
    number_width = len(str(largest_line))
    rows = [
        _render_row(
            row, number_width=number_width, max_width=max_width, color=color
        )
        for row in file["rows"]
    ]
    return "\n".join((header, *rows))


def _file_title(file):
    old_path = file["old_path"]
    new_path = file["new_path"]
    if old_path == UNIFIED_DIFF_NULL_PATH:
        return "Created ", new_path
    if new_path == UNIFIED_DIFF_NULL_PATH:
        return "Deleted ", old_path
    if old_path != new_path:
        return "Moved ", f"{old_path} -> {new_path}"
    return "Patched ", new_path


def _render_row(row, *, number_width, max_width, color):
    if row["kind"] in {"hunk", "meta"}:
        return _style(row["text"], MUTED, color)
    old_line = "" if row["old_line"] is None else str(row["old_line"])
    new_line = "" if row["new_line"] is None else str(row["new_line"])
    sign = {"added": "+", "removed": "-", "context": " "}[row["kind"]]
    gutter = f"{old_line:>{number_width}} {new_line:>{number_width}} {sign} "
    content_width = max(1, max_width - len(gutter))
    wrapped = wrap_display(row["text"], content_width)
    continuation = " " * len(gutter)
    lines = [f"{gutter}{wrapped[0]}"]
    lines.extend(f"{continuation}{line}" for line in wrapped[1:])
    style = {"added": ADDED, "removed": REMOVED, "context": LIGHT_GREY}[
        row["kind"]
    ]
    return "\n".join(_style(line, style, color) for line in lines)


def _style(text, code, color):
    if not color:
        return text
    return f"\x1b[{code}m{text}\x1b[0m"
