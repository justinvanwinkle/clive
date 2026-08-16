"""Parse and apply the V4A patch document format.

A patch document is the model-native batch edit format:

    *** Begin Patch
    *** Update File: path/to/file
    @@ optional anchor line
     context line
    -removed line
    +inserted line
    *** Add File: path/to/new
    +content line
    *** Delete File: path/to/old
    *** End Patch

Hunks locate themselves by context lines, never line numbers. Matching
tries exact lines first, then ignores trailing whitespace, then ignores
leading and trailing whitespace; each pass takes the first match at or
after the current position, so hunks apply top to bottom.
"""

BEGIN_MARKER = "*** Begin Patch"
END_MARKER = "*** End Patch"
END_OF_FILE_MARKER = "*** End of File"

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
    if not lines or lines[0] != BEGIN_MARKER:
        message = f"patch must start with {BEGIN_MARKER!r}"
        raise PatchError(message)
    if lines[-1] != END_MARKER:
        message = f"patch must end with {END_MARKER!r}"
        raise PatchError(message)

    sections = []
    index = 1
    end = len(lines) - 1
    while index < end:
        line = lines[index]
        if line.startswith("*** Add File: "):
            index = _parse_add(lines, index, end, sections)
        elif line.startswith("*** Update File: "):
            index = _parse_update(lines, index, end, sections)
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


def _parse_add(lines, index, end, sections):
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
    sections.append({"action": "add", "path": path, "content": content})
    return index


def _parse_update(lines, index, end, sections):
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
        if body == END_OF_FILE_MARKER:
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
    sections.append({
        "action": "update",
        "path": path,
        "move_to": move_to,
        "hunks": hunks,
    })
    return index


def apply_update(content, hunks):
    lines = content.split("\n")
    position = 0
    for hunk in hunks:
        anchor = hunk["anchor"]
        if anchor is not None:
            anchor_index = _find_sequence(lines, [anchor], position)
            if anchor_index < 0:
                message = f"anchor not found: {anchor!r}"
                raise PatchError(message)
            position = anchor_index + 1
        pattern = [text for kind, text in hunk["lines"] if kind != "+"]
        replacement = [text for kind, text in hunk["lines"] if kind != "-"]
        if pattern:
            start = _find_sequence(lines, pattern, position)
            if start < 0:
                shown = next(
                    (text for text in pattern if text.strip()), pattern[0]
                )
                message = f"context not found: {shown!r}"
                raise PatchError(message)
            lines[start : start + len(pattern)] = replacement
            position = start + len(replacement)
        else:
            if anchor is None:
                message = "hunk has no context or anchor"
                raise PatchError(message)
            lines[position:position] = replacement
            position += len(replacement)
    return "\n".join(lines)


def _find_sequence(lines, pattern, start):
    for compare in _COMPARERS:
        for index in range(start, len(lines) - len(pattern) + 1):
            if all(
                compare(lines[index + offset], pattern[offset])
                for offset in range(len(pattern))
            ):
                return index
    return -1
