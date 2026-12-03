from clive.constants import PATCH_BEGIN_MARKER
from clive.constants import PATCH_END_MARKER
from clive.constants import PATCH_END_OF_FILE_MARKER

_COMPARERS = (
    lambda ours, theirs: ours == theirs,
    lambda ours, theirs: ours.rstrip() == theirs.rstrip(),
    lambda ours, theirs: ours.strip() == theirs.strip(),
)


class PatchError(Exception):
    pass


def parse_document(text):
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines or lines[0] != PATCH_BEGIN_MARKER:
        message = f"patch must start with {PATCH_BEGIN_MARKER!r}"
        raise PatchError(message)
    if lines[-1] != PATCH_END_MARKER:
        message = f"patch must end with {PATCH_END_MARKER!r}"
        raise PatchError(message)

    sections = []
    index = 1
    end = len(lines) - 1
    while index < end:
        line = lines[index]
        if line.startswith("*** Add File: "):
            section, index = _parse_add(lines, index, end)
            sections.append(section)
        elif line.startswith("*** Update File: "):
            section, index = _parse_update(lines, index, end)
            sections.append(section)
        elif line.startswith("*** Delete File: "):
            path = line.removeprefix("*** Delete File: ").strip()
            sections.append({"action": "delete", "path": path})
            index += 1
        elif line == "":
            index += 1
        else:
            message = f"line {index + 1}: unknown marker {line!r}"
            raise PatchError(message)
    if not sections:
        message = "patch contains no file sections"
        raise PatchError(message)
    return sections


def _parse_add(lines, index, end):
    path = lines[index].removeprefix("*** Add File: ").strip()
    index += 1
    content_lines = []
    while index < end and not lines[index].startswith("*** "):
        body = lines[index]
        if not body.startswith("+"):
            message = f"line {index + 1}: added file lines must start with '+'"
            raise PatchError(message)
        content_lines.append(body[1:])
        index += 1
    content = "\n".join(content_lines) + "\n" if content_lines else ""
    return {"action": "add", "path": path, "content": content}, index


def _parse_update(lines, index, end):
    path = lines[index].removeprefix("*** Update File: ").strip()
    index += 1
    move_to = None
    if index < end and lines[index].startswith("*** Move to: "):
        move_to = lines[index].removeprefix("*** Move to: ").strip()
        index += 1
    hunks = []
    current_lines = None
    while index < end:
        body = lines[index]
        if body == PATCH_END_OF_FILE_MARKER:
            if not hunks:
                message = "end-of-file marker needs a preceding hunk"
                raise PatchError(message)
            hunks[-1] = {**hunks[-1], "end_of_file": True}
            index += 1
            continue
        if body.startswith("*** "):
            break
        if body.startswith("@@"):
            anchor = body[2:].strip() or None
            current_lines = []
            hunks.append({"anchor": anchor, "lines": current_lines})
        else:
            if body == "":
                kind, text = " ", ""
            elif body[0] in (" ", "-", "+"):
                kind, text = body[0], body[1:]
            else:
                message = f"line {index + 1}: unexpected patch line"
                raise PatchError(message)
            if current_lines is None:
                current_lines = []
                hunks.append({"anchor": None, "lines": current_lines})
            current_lines.append((kind, text))
        index += 1
    if not hunks:
        message = f"update for {path} has no hunks"
        raise PatchError(message)
    section = {
        "action": "update",
        "path": path,
        "move_to": move_to,
        "hunks": hunks,
    }
    return section, index


def apply_update(content, hunks, *, exact=False):
    lines = content.split("\n")
    comparers = _COMPARERS[:1] if exact else _COMPARERS
    position = 0
    for hunk in hunks:
        anchor = hunk["anchor"]
        if anchor is not None:
            anchor_index = _find_sequence(lines, [anchor], position, comparers)
            if anchor_index < 0:
                message = f"anchor not found: {anchor!r}"
                raise PatchError(message)
            position = anchor_index + 1
        pattern = [text for kind, text in hunk["lines"] if kind != "+"]
        replacement = [text for kind, text in hunk["lines"] if kind != "-"]
        if pattern:
            start = _find_sequence(
                lines,
                pattern,
                position,
                comparers,
                end_of_file=hunk.get("end_of_file"),
            )
            if start < 0:
                shown = next(
                    (text for text in pattern if text.strip()), pattern[0]
                )
                message = f"context not found: {shown!r}"
                raise PatchError(message)
            lines[start : start + len(pattern)] = replacement
            position = start + len(replacement)
        else:
            if hunk.get("end_of_file"):
                position = len(lines) - (lines[-1] == "")
                lines[position:position] = replacement
                position += len(replacement)
                continue
            if anchor is None:
                message = "hunk has no context or anchor"
                raise PatchError(message)
            lines[position:position] = replacement
            position += len(replacement)
    return "\n".join(lines)


def _find_sequence(lines, pattern, start, comparers, *, end_of_file=False):
    end = len(lines)
    if end_of_file and lines[-1] == "" and pattern[-1] != "":
        end -= 1
    candidates = range(start, end - len(pattern) + 1)
    if end_of_file:
        index = end - len(pattern)
        candidates = (index,) if index >= start else ()
    for compare in comparers:
        for index in candidates:
            if all(
                compare(lines[index + offset], pattern[offset])
                for offset in range(len(pattern))
            ):
                return index
    return -1
