"""Streaming Markdown styling for terminal display.

The model streams raw Markdown in response text; the conversation and
session logs keep it verbatim. This module styles a small construct set
with ANSI escapes as text arrives: ATX headings, **bold**, *italic*,
`inline code`, and ``` fenced code blocks. Every other construct passes
through unchanged. Emphasis and code spans resolve within one line and a
fence within one block, so a chunk boundary can only delay output, never
change what is displayed.
"""

HEADING_STYLE = "1;38;2;220;220;220"
CODE_STYLE = "38;2;209;154;102"

# Give up waiting for a closing marker past this many characters and
# emit the text literally, so a stray marker cannot stall streaming.
INLINE_LIMIT = 200


class MarkdownStyler:
    def __init__(self):
        self._pending = ""
        self._at_line_start = True
        self._in_fence = False

    def feed(self, text, base_style):
        """Style what is resolvable, keeping ambiguous tails pending."""
        self._pending += text
        return self._drain(base_style, final=False)

    def flush(self, base_style):
        """Resolve pending text as if the input ended here."""
        return self._drain(base_style, final=True)

    def _drain(self, base_style, final):
        output = []
        progressing = True
        while self._pending and progressing:
            if self._in_fence:
                progressing = self._fence_line(output, final)
            elif self._at_line_start:
                progressing = self._line_start(output, final)
            else:
                progressing = self._inline(output, base_style, final)
        return "".join(output)

    def _fence_line(self, output, final):
        line, newline, rest = self._pending.partition("\n")
        if not newline and not final:
            return False
        self._pending = rest
        if line.rstrip() == "```":
            self._in_fence = False
            return True
        text = f"{line}{newline}"
        if text:
            output.append(_styled(text, CODE_STYLE))
        return True

    def _line_start(self, output, final):
        pending = self._pending
        if pending.startswith("```"):
            _, newline, rest = pending.partition("\n")
            if not newline and not final:
                return False
            self._pending = rest
            self._in_fence = True
            return True
        # One or two backticks at a line start may still grow into a
        # fence marker with more input.
        if pending in ("`", "``") and not final:
            return False
        if pending[0] == "#":
            return self._heading(output, final)
        self._at_line_start = False
        return True

    def _heading(self, output, final):
        line, newline, rest = self._pending.partition("\n")
        if not newline and not final and len(line) <= INLINE_LIMIT:
            return False
        marks, space, text = line.partition(" ")
        is_heading = (
            0 < len(marks) <= 6
            and not marks.strip("#")
            and bool(space)
            and bool(text.strip())
        )
        if not is_heading:
            self._at_line_start = False
            return True
        self._pending = rest
        output.append(_styled(f"{text}{newline}", HEADING_STYLE))
        self._at_line_start = bool(newline)
        return True

    def _inline(self, output, base_style, final):
        pending = self._pending
        newline = pending.find("\n")
        boundary = len(pending) if newline < 0 else newline
        special = _next_special(pending, boundary)
        if special is None:
            if newline < 0:
                self._emit_plain(output, pending, base_style)
                self._pending = ""
                return True
            self._emit_plain(output, pending[: newline + 1], base_style)
            self._pending = pending[newline + 1 :]
            self._at_line_start = True
            return True
        if special > 0:
            self._emit_plain(output, pending[:special], base_style)
            self._pending = pending[special:]
            return True
        if pending[0] == "`":
            return self._code_span(output, base_style, final)
        return self._emphasis(output, base_style, final)

    def _code_span(self, output, base_style, final):
        pending = self._pending
        close = pending.find("`", 1)
        newline = pending.find("\n")
        if close < 0 or (0 <= newline < close):
            if newline < 0 and not final and len(pending) <= INLINE_LIMIT:
                return False
            self._emit_plain(output, "`", base_style)
            self._pending = pending[1:]
            return True
        content = pending[1:close]
        if not content:
            self._emit_plain(output, "``", base_style)
            self._pending = pending[close + 1 :]
            return True
        output.append(_styled(content, CODE_STYLE))
        self._pending = pending[close + 1 :]
        return True

    def _emphasis(self, output, base_style, final):
        pending = self._pending
        # A lone asterisk may still grow into a bold marker.
        if pending == "*" and not final:
            return False
        if pending.startswith("**"):
            bold = _bold(base_style)
            return self._paired(output, "**", bold, base_style, final)
        italic = _italic(base_style)
        return self._paired(output, "*", italic, base_style, final)

    def _paired(self, output, marker, params, base_style, final):
        pending = self._pending
        size = len(marker)
        close = pending.find(marker, size + 1)
        newline = pending.find("\n")
        if close < 0 or (0 <= newline < close):
            if newline < 0 and not final and len(pending) <= INLINE_LIMIT:
                return False
            self._emit_plain(output, marker, base_style)
            self._pending = pending[size:]
            return True
        content = pending[size:close]
        if content[0].isspace() or content[-1].isspace():
            self._emit_plain(output, marker, base_style)
            self._pending = pending[size:]
            return True
        output.append(_styled(content, params))
        self._pending = pending[close + size :]
        return True

    def _emit_plain(self, output, text, base_style):
        output.append(_styled(text, base_style))


def _next_special(text, boundary):
    indexes = [
        index
        for index in (text.find("`"), text.find("*"))
        if 0 <= index < boundary
    ]
    return min(indexes) if indexes else None


def _styled(text, params):
    if params is None:
        return f"\x1b[0m{text}"
    return f"\x1b[0;{params}m{text}"


def _bold(base_style):
    return "1" if base_style is None else f"1;{base_style}"


def _italic(base_style):
    return "3" if base_style is None else f"3;{base_style}"
