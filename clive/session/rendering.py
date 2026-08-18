"""Streaming model and session-log rendering for terminal display.

The model streams raw Markdown in response text; the conversation and
session logs keep it verbatim. This module styles a small construct set
with ANSI escapes as text arrives: ATX headings, bullet, ordered and task
lists, blockquotes, horizontal rules, **bold**, *italic*, ~~strikethrough~~,
[links](url), `inline code`, and ``` fenced code blocks. Every other
construct passes through unchanged. Line constructs resolve within one
line and a fence within one block, so a chunk boundary can only delay
output, never change what is displayed.

A fenced block naming a known language is syntax highlighted line by line
as it streams, by re-reading the block so far. Longer blocks gather
several lines per pass, keeping the cost per line flat.

A construct left open, such as an unterminated block comment, has no
settled color until the line that closes it arrives, and lexers disagree
on how to say so. Some report an error, and those lines are held back
rather than shown in a color that would change. Others resolve the open
construct confidently but wrongly, so re-reading recolors lines already
displayed; those are repainted as soon as a later line settles them,
rather than at the end of the block. Rendering therefore emits ordered
operations, appending text and repainting earlier text, and callers must
apply them in order.
"""

import hashlib
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path
from xml.parsers import expat
from xml.sax.saxutils import escape
from xml.sax.saxutils import quoteattr

from pygments import highlight
from pygments.formatters.terminal256 import TerminalTrueColorFormatter
from pygments.lexers import get_lexer_by_name
from pygments.token import Error
from pygments.util import ClassNotFound

from clive.constants import COMMAND_OUTPUT_DIRECTORY
from clive.constants import CYAN
from clive.session.history import ALREADY_STREAMED
from clive.session.history import append_prefix
from clive.terminal.diff import render_unified_diff
from clive.terminal.table import StreamingTable
from clive.tools.shell import truncation_marker

GREEN = "38;2;120;200;140"
LIGHT_GREY = "38;2;160;160;160"
INPUT_BACKGROUND = "48;2;24;24;24"
DIAGNOSTIC_COLOR = "#606060"

HEADING_STYLE = "1;38;2;220;220;220"
CODE_STYLE = "38;2;209;154;102"
# Dimmer than response text: reasoning supports the answer, and a tool
# call reports what was asked rather than what the user asked for.
REASONING_STYLE = "38;2;110;110;110"
CALL_STYLE = "38;2;140;140;140"
MARKER_STYLE = CYAN
DONE_STYLE = GREEN
QUOTE_STYLE = "38;2;120;120;120"
RULE_STYLE = "38;2;90;90;90"
LINK_STYLE = f"4;{CYAN}"

BULLET = "-"
CHECKED_BOX = "[x]"
UNCHECKED_BOX = "[ ]"
QUOTE_BAR = "| "

# Chosen to match the palette above: its literal color is CODE_STYLE and
# its operator color is CYAN, so highlighted code sits in the same family
# as the rest of the terminal output.
CODE_THEME = "one-dark"

# See _highlight_batch: blocks up to this many lines highlight every line.
HIGHLIGHT_BATCH_DIVISOR = 24

_STYLE_PATTERN = re.compile(r"\x1b\[([0-9;]*)m")
_JOURNAL_ROOT = re.compile(
    r"(?m)^<(response|reasoning|call|clive|user|command-output)\b"
)

# Give up waiting for a closing marker past this many characters and
# emit the text literally, so a stray marker cannot stall streaming.
INLINE_LIMIT = 200

# A tool call's arguments can hold a whole patch document, which the
# diff below it already shows. prefix.log keeps them in full; the
# display shows this much so the call stays readable.
CALL_DISPLAY_LIMIT = 200

DIGEST_LENGTH = 12

# LSP DiagnosticSeverity values.
SEVERITY_NAMES = {1: "error", 2: "warning", 3: "info", 4: "hint"}


class _XmlTerminalFilter:
    def __init__(self, color, base_directory=None, stream=None):
        self._color = color
        self._base_directory = base_directory
        self._stream = stream or sys.stdout
        self._styles = [None]
        self._elements = []
        self._markdown = MarkdownStyler(_terminal_width())
        self._last_character = None
        self._wrote_colored_text = False
        self._table = None
        self._rendered_table = ""
        self._diff = None
        self._call = None
        self._call_name = ""
        self._degraded = False
        self._parser = expat.ParserCreate()
        self._parser.StartElementHandler = self._start_element
        self._parser.EndElementHandler = self._end_element
        self._parser.CharacterDataHandler = self._write_text
        self._parser.Parse("<stream>")

    def __enter__(self):
        return self

    def __exit__(self, error_type, error, traceback):
        if error_type is None:
            self.close()
        else:
            self._finish_output()
    def feed(self, fragment):
        if not self._color or self._degraded:
            self._write_raw(fragment)
            return
        try:
            self._parser.Parse(fragment)
        except expat.ExpatError:
            self._degrade(fragment)

    def close(self):
        if not self._color or self._degraded:
            self._finish_output()
            return
        try:
            is_final = True
            self._parser.Parse("</stream>", is_final)
        except expat.ExpatError:
            self._degrade("")
        finally:
            self._finish_output()

    def _degrade(self, fragment):
        self._degraded = True
        self._flush_markdown()
        buffered = []
        if self._table is not None:
            buffered.append(self._table.raw)
            self._table = None
        if self._diff is not None:
            buffered.append("".join(self._diff))
            self._diff = None
        pending = "".join(buffered)
        if pending:
            self._write_styled(pending)
        if fragment:
            self._write_raw(f"\x1b[0m{fragment}")

    def _start_element(self, name, attributes):
        if name == "stream":
            return
        self._flush_markdown()
        self._elements.append(name)
        style_code = self._styles[-1]
        if name == "response":
            style_code = LIGHT_GREY
        elif name == "reasoning":
            style_code = REASONING_STYLE
        elif name == "call":
            style_code = CALL_STYLE
            self._call = []
            self._call_name = attributes.get("name", "")
        elif name == "command-output":
            # Command bytes own their terminal styling.  Without a reset,
            # uncolored output inherits the surrounding XML element's color
            # during replay, even though it used the terminal default live.
            if self._styles[-1] is not None:
                self._write_raw("\x1b[0m")
            self._write_raw(
                command_output_text(self._base_directory, attributes)
            )
        elif name == "clive":
            style_code = LIGHT_GREY
        elif name == "span":
            span_style = _truecolor(attributes.get("color"))
            if span_style is not None:
                style_code = span_style
        elif name == "ref":
            style_code = f"4;{CYAN}"
        elif name == "table":
            self._table = StreamingTable(max_width=_terminal_width())
            self._rendered_table = ""
        elif name == "diff":
            self._diff = []
        self._styles.append(style_code)

    def _end_element(self, name):
        if name == "stream":
            return
        self._flush_markdown()
        self._elements.pop()
        if name == "table":
            if self._color and self._table is not None:
                table = self._table
                try:
                    rendered = table.finish()
                except ValueError:
                    self._abandon_table()
                else:
                    self._table = None
                    if _can_replace_output(self._stream):
                        if rendered != self._rendered_table:
                            self._replace_table(rendered)
                    else:
                        self._write_text(rendered)
            self._table = None
        elif name == "diff":
            if self._color:
                diff = self._diff
                assert diff is not None
                self._write_diff("".join(diff))
            self._diff = None
        elif name == "call":
            if self._color:
                call = self._call
                assert call is not None
                self._write_styled(
                    _call_display(self._call_name, "".join(call))
                )
            self._call = None
        self._styles.pop()

    def _write_text(self, text):
        if self._diff is not None:
            self._diff.append(text)
            return
        if self._call is not None:
            self._call.append(text)
            return
        if not self._color or not text:
            return
        if self._table is not None:
            try:
                for rendered in self._table.feed(text):
                    self._replace_table(rendered)
            except ValueError:
                self._abandon_table()
            return
        if self._markdown_active():
            self._perform(self._markdown.feed(text, self._styles[-1]))
            return
        self._write_styled(text)

    def _perform(self, operations):
        for operation in operations:
            if operation[0] == "text":
                self._write_raw(operation[1])
                self._wrote_colored_text = True
            else:
                self._repaint(*operation[1:])

    def _repaint(self, previous, whole, fresh):
        """Rewrite a code block whose colors a later line changed."""
        replacement = getattr(self._stream, "replace_output", None)
        # Repainting rewrites in place from the cursor, so a block that
        # has already scrolled off the top cannot be reached. Appending
        # what is new keeps the text, losing only the correction.
        if not callable(replacement) or not _fits_on_screen(previous):
            if fresh:
                self._write_raw(fresh)
                self._wrote_colored_text = True
            return
        replacement(previous, whole)
        self._wrote_colored_text = True
        self._last_character = "\n"

    def _markdown_active(self):
        styled = {"response", "reasoning"}
        return bool(styled.intersection(self._elements)) and self._elements[
            -1
        ] in ("response", "reasoning", "span")

    def _flush_markdown(self):
        self._perform(self._markdown.flush(self._styles[-1]))

    def _write_styled(self, text):
        style_code = self._styles[-1]
        prefix = "\x1b[0m" if style_code is None else f"\x1b[{style_code}m"
        self._write_raw(f"{prefix}{text}", last_character=text[-1])
        self._wrote_colored_text = True

    def _abandon_table(self):
        table = self._table
        assert table is not None
        self._table = None
        if table.raw:
            self._write_styled(table.raw)

    def _replace_table(self, rendered):
        replacement = getattr(self._stream, "replace_output", None)
        if callable(replacement):
            if not self._rendered_table:
                style_code = self._styles[-1]
                prefix = (
                    "\x1b[0m" if style_code is None else f"\x1b[{style_code}m"
                )
                print(prefix, end="", file=self._stream, flush=True)
                self._wrote_colored_text = True
            replacement(self._rendered_table, rendered)
        self._rendered_table = rendered
        self._last_character = rendered[-1]

    def _write_diff(self, document):
        rendered = render_unified_diff(document, max_width=_terminal_width())
        self._write_raw(rendered, last_character=rendered[-1])
        self._wrote_colored_text = True

    def _write_raw(self, text, *, last_character=None):
        if not text:
            return
        print(text, end="", file=self._stream, flush=True)
        self._last_character = last_character or text[-1]

    def _finish_output(self):
        if self._color and self._wrote_colored_text:
            print("\x1b[0m", end="", file=self._stream, flush=True)
        if self._last_character not in (None, "\n"):
            print(file=self._stream)


class MarkdownStyler:
    def __init__(self, width=80):
        self._width = width
        self._pending = ""
        self._at_line_start = True
        self._in_fence = False
        self._fence_lexer = None
        self._fence_lines = []
        self._fence_shown = 0
        self._fence_lexed = 0
        self._fence_output = []
        self._ops = []
        # A blockquote colors the rest of its line, overriding the style
        # the surrounding element asked for.
        self._line_style = None

    def feed(self, text, base_style):
        """Style what is resolvable, keeping ambiguous tails pending.

        Returns ordered operations: ("text", styled) to append, and
        ("repaint", previous, whole, fresh) to rewrite a code block whose
        colors changed, falling back to appending fresh if the terminal
        cannot rewrite. Order matters, so callers must apply them in turn.
        """
        self._pending += text
        return self._drain(base_style, final=False)

    def flush(self, base_style):
        """Resolve pending text as if the input ended here."""
        return self._drain(base_style, final=True)

    def _drain(self, base_style, final):
        output = []
        self._ops = []
        progressing = True
        while self._pending and progressing:
            if self._in_fence:
                progressing = self._fence_line(output, final)
            elif self._at_line_start:
                progressing = self._line_start(output, base_style, final)
            else:
                style_code = self._line_style or base_style
                progressing = self._inline(output, style_code, final)
        self._close_text(output)
        return self._ops

    def _close_text(self, output):
        """Seal the text written so far so a repaint can follow it."""
        if output:
            self._ops.append(("text", "".join(output)))
            del output[:]

    def _fence_line(self, output, final):
        line, newline, rest = self._pending.partition("\n")
        if not newline and not final:
            return False
        self._pending = rest
        if line.rstrip() == "```":
            self._close_fence(output)
            return True
        text = f"{line}{newline}"
        if not text:
            return True
        self._fence_lines.append(text)
        if self._fence_lexer is None:
            output.append(_styled(text, CODE_STYLE))
            return True
        unlexed = len(self._fence_lines) - self._fence_lexed
        if unlexed >= _highlight_batch(len(self._fence_lines)):
            self._show_highlighted(output, closing=False)
        return True

    def _show_highlighted(self, output, *, closing):
        """Show every line the block so far colors the same way for good.

        Some lexers report an open construct as an error, which holds its
        lines back until it closes. Others resolve it confidently the
        wrong way, so re-reading the block can also recolor lines already
        on screen; those are repainted as soon as the block says so.
        """
        source = "".join(self._fence_lines)
        self._fence_lexed = len(self._fence_lines)
        lines = highlight_code(source, self._fence_lexer).split("\n")
        if closing:
            # Nothing more is coming, so an unclosed construct is the
            # truth about this block rather than a guess about it.
            settled = len(self._fence_lines)
        else:
            settled = _settled_lines(source, self._fence_lexer)
        # Token boundaries commonly shift without changing any color, and
        # repainting those would flicker for no visible gain.
        on_screen = "".join(self._fence_output)
        reread = _joined(lines[: self._fence_shown])
        if not _renders_same(on_screen, reread):
            whole = _joined(lines[:settled])
            fresh = _joined(lines[self._fence_shown : settled])
            plain = "".join(self._fence_lines[: self._fence_shown])
            self._close_text(output)
            self._ops.append(("repaint", plain, whole, fresh))
            self._fence_output = [whole]
            self._fence_shown = settled
            return
        if settled <= self._fence_shown:
            return
        text = _joined(lines[self._fence_shown : settled])
        self._fence_shown = settled
        self._fence_output.append(text)
        output.append(text)

    def _close_fence(self, output):
        self._in_fence = False
        if self._fence_lexer is not None and self._fence_lines:
            self._show_highlighted(output, closing=True)
        self._fence_lexer = None
        self._fence_lines = []
        self._fence_shown = 0
        self._fence_lexed = 0
        self._fence_output = []

    def _line_start(self, output, base_style, final):
        indent = _leading_blanks(self._pending)
        if len(indent) == len(self._pending):
            if not final:
                return False
            self._emit_plain(output, indent, base_style)
            self._pending = ""
            return True
        rest = self._pending[len(indent) :]
        handled = self._try_fence(rest, final)
        if handled is None:
            handled = self._try_heading(output, rest, final)
        if handled is None:
            handled = self._try_rule(output, rest, final)
        if handled is None:
            handled = self._try_task(output, indent, rest, base_style, final)
        if handled is None:
            handled = self._try_bullet(output, indent, rest, base_style, final)
        if handled is None:
            handled = self._try_ordered(output, indent, rest, base_style, final)
        if handled is None:
            handled = self._try_quote(output, indent, rest, base_style, final)
        if handled is not None:
            return handled
        self._at_line_start = False
        return True

    def _try_fence(self, rest, final):
        if not rest.startswith("`"):
            return None
        if rest.startswith("```"):
            info, newline, tail = rest.partition("\n")
            if not newline and not final:
                return False
            self._pending = tail
            self._in_fence = True
            self._fence_lexer = _fence_lexer(info)
            self._fence_lines = []
            self._fence_shown = 0
            self._fence_lexed = 0
            self._fence_output = []
            return True
        # One or two backticks at a line start may still grow into a
        # fence marker with more input.
        if rest in ("`", "``") and not final:
            return False
        return None

    def _try_heading(self, output, rest, final):
        if not rest.startswith("#"):
            return None
        line, newline, tail = rest.partition("\n")
        if not newline and not final and len(line) <= INLINE_LIMIT:
            return False
        marks, space, text = line.partition(" ")
        is_heading = (
            len(marks) <= 6
            and not marks.strip("#")
            and bool(space)
            and bool(text.strip())
        )
        if not is_heading:
            return None
        self._pending = tail
        output.append(_styled(f"{text}{newline}", HEADING_STYLE))
        self._at_line_start = bool(newline)
        return True

    def _try_rule(self, output, rest, final):
        marker = rest[0]
        if marker not in "-*_":
            return None
        line, newline, tail = rest.partition("\n")
        compact = line.replace(" ", "").replace("\t", "")
        if len(compact) < 3:
            # Too few markers to be a rule yet, but more may arrive.
            if not newline and not final and set(compact) == {marker}:
                return False
            return None
        if set(compact) != {marker}:
            return None
        if not newline and not final:
            return False
        self._pending = tail
        rule = BULLET * max(3, self._width)
        output.append(_styled(f"{rule}{newline}", RULE_STYLE))
        self._at_line_start = bool(newline)
        return True

    def _try_task(self, output, indent, rest, base_style, final):
        if rest[0] not in "-*+":
            return None
        for size, expected in ((2, " "), (3, "[")):
            if len(rest) < size:
                return None if final else False
            if rest[size - 1] != expected:
                return None
        if len(rest) < 6:
            return None if final else False
        if "\n" in rest[:6]:
            return None
        if rest[3] not in " xX" or rest[4] != "]" or rest[5] not in " \n":
            return None
        checked = rest[3] in "xX"
        box = CHECKED_BOX if checked else UNCHECKED_BOX
        self._emit_plain(output, indent, base_style)
        output.append(_styled(box, DONE_STYLE if checked else base_style))
        self._consume_marker(output, rest, 5, base_style)
        return True

    def _try_bullet(self, output, indent, rest, base_style, final):
        if rest[0] not in "-*+":
            return None
        if len(rest) < 2:
            return None if final else False
        if rest[1] not in " \n":
            return None
        self._emit_plain(output, indent, base_style)
        output.append(_styled(BULLET, MARKER_STYLE))
        self._consume_marker(output, rest, 1, base_style)
        return True

    def _try_ordered(self, output, indent, rest, base_style, final):
        if not rest[0].isdigit():
            return None
        digits = len(rest) - len(rest.lstrip("0123456789"))
        if digits == len(rest):
            return None if final else False
        if rest[digits] not in ".)":
            return None
        if len(rest) < digits + 2:
            return None if final else False
        if rest[digits + 1] not in " \n":
            return None
        self._emit_plain(output, indent, base_style)
        output.append(_styled(f"{rest[:digits]}.", MARKER_STYLE))
        self._consume_marker(output, rest, digits + 1, base_style)
        return True

    def _try_quote(self, output, indent, rest, base_style, final):
        if rest[0] != ">":
            return None
        # The separating space decides how much of the marker to drop.
        if len(rest) < 2 and not final:
            return False
        self._emit_plain(output, indent, base_style)
        output.append(_styled(QUOTE_BAR, QUOTE_STYLE))
        self._line_style = QUOTE_STYLE
        self._pending = rest[2:] if rest[1:2] == " " else rest[1:]
        self._at_line_start = False
        return True

    def _consume_marker(self, output, rest, size, base_style):
        """Drop a line marker, keeping one separating space if present."""
        if rest[size] == " ":
            self._emit_plain(output, " ", base_style)
            size += 1
        self._pending = rest[size:]
        self._at_line_start = False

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
            self._line_style = None
            return True
        if special > 0:
            self._emit_plain(output, pending[:special], base_style)
            self._pending = pending[special:]
            return True
        if pending[0] == "`":
            return self._code_span(output, base_style, final)
        if pending[0] == "[":
            return self._link(output, base_style, final)
        if pending[0] == "~":
            return self._strike(output, base_style, final)
        return self._emphasis(output, base_style, final)

    def _link(self, output, base_style, final):
        pending = self._pending
        newline = pending.find("\n")
        limit = len(pending) if newline < 0 else newline
        label_end = pending.find("]")
        if not 0 < label_end < limit:
            return self._literal(output, "[", base_style, final)
        if len(pending) < label_end + 2:
            return self._literal(output, "[", base_style, final)
        if pending[label_end + 1] != "(":
            return self._literal(output, "[", base_style, final)
        target_end = pending.find(")", label_end + 2)
        if not 0 < target_end < limit:
            return self._literal(output, "[", base_style, final)
        output.append(_styled(pending[1:label_end], LINK_STYLE))
        self._pending = pending[target_end + 1 :]
        return True

    def _strike(self, output, base_style, final):
        pending = self._pending
        # A lone tilde may still grow into a strikethrough marker.
        if pending == "~" and not final:
            return False
        if not pending.startswith("~~"):
            return self._literal(output, "~", base_style, final)
        struck = _strikethrough(base_style)
        return self._paired(output, "~~", struck, base_style, final)

    def _literal(self, output, marker, base_style, final):
        """Emit an unmatched marker as text once it cannot open a span."""
        pending = self._pending
        if "\n" not in pending and not final and len(pending) <= INLINE_LIMIT:
            return False
        self._emit_plain(output, marker, base_style)
        self._pending = pending[len(marker) :]
        return True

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
        if text:
            output.append(_styled(text, base_style))


def _fence_lexer(info):
    """The lexer a fence line names, or None when it names none we know."""
    words = info.lstrip("`").strip().split()
    if not words:
        return None
    try:
        return get_lexer_by_name(words[0])
    except ClassNotFound:
        return None


def _highlight_batch(line_count):
    """How many new lines to gather before highlighting the block again.

    Highlighting re-reads the whole block, so highlighting on every line
    costs O(n^2) over a block. Growing the batch with the block keeps the
    amortized cost per line flat, at the price of showing longer blocks
    slightly behind. Blocks up to the divisor still highlight every line.
    """
    return max(1, line_count // HIGHLIGHT_BATCH_DIVISOR)


def highlight_code(source, lexer):
    formatter = TerminalTrueColorFormatter(style=CODE_THEME)
    return highlight(source, lexer, formatter)


def _joined(lines):
    return "".join(f"{line}\n" for line in lines)


def _settled_lines(source, lexer):
    """How many leading lines no later text can recolor.

    A construct left open by the text so far, such as an unterminated
    block comment, lexes as an error until the line that closes it
    arrives. Lines from that point on are a guess, so they are held back
    rather than shown in a color a later line would change.
    """
    for offset, token, _ in lexer.get_tokens_unprocessed(source):
        if token in Error:
            return source.count("\n", 0, offset)
    return source.count("\n")


def _renders_same(first, second):
    """Whether two styled strings put every character in the same color."""
    return _styled_characters(first) == _styled_characters(second)


def _styled_characters(text):
    pairs = []
    style_code = None
    index = 0
    while index < len(text):
        match = _STYLE_PATTERN.match(text, index)
        if match:
            style_code = match.group(1)
            index = match.end()
            continue
        pairs.append((style_code, text[index]))
        index += 1
    return pairs


def _call_display(name, arguments):
    try:
        values = json.loads(arguments)
    except ValueError:
        text = " ".join(arguments.split())
        return _limited_call_display(f"{name} {text}".rstrip())
    if name == "run" and isinstance(values, dict):
        command = values.get("command")
        if isinstance(command, list) and all(
            isinstance(argument, str) for argument in command
        ):
            return _limited_call_display(f"run {shlex.join(command)}")
    if name == "fs" and isinstance(values, dict):
        operations = values.get("ops")
        if isinstance(operations, list):
            lines = ["fs"]
            lines.extend(_fs_operation_display(op) for op in operations)
            return _limited_call_display("\n".join(lines))
    readable = _readable_value(values)
    text = f"{name}\n{readable}" if readable else name
    return _limited_call_display(text)


def _limited_call_display(text):
    if len(text) > CALL_DISPLAY_LIMIT:
        text = f"{text[:CALL_DISPLAY_LIMIT]}..."
    return f"{text}\n"


def _fs_operation_display(operation):
    if not isinstance(operation, dict):
        return f"  {_scalar_text(operation)}"
    key = operation.get("key", "?")
    action = operation.get("op", "?")
    detail = ""
    if action in {"read", "diagnostics"}:
        detail = _scalar_text(operation.get("path"))
    elif action == "undo":
        detail = _scalar_text(operation.get("of"))
    elif action == "patch":
        document = operation.get("document")
        if isinstance(document, str):
            paths = re.findall(
                r"(?m)^\*\*\* (?:Add|Update|Delete) File: (.+)$", document
            )
            detail = ", ".join(paths)
    suffix = f" {detail}" if detail else ""
    return f"  {key}: {action}{suffix}"


def _readable_value(value, indent=0):
    prefix = " " * indent
    if isinstance(value, dict):
        lines = []
        for key, item in value.items():
            if isinstance(item, dict | list):
                lines.append(f"{prefix}{key}:")
                lines.append(_readable_value(item, indent + 2))
            else:
                lines.append(f"{prefix}{key}: {_scalar_text(item)}")
        return "\n".join(lines)
    if isinstance(value, list):
        lines = []
        for item in value:
            if isinstance(item, dict | list):
                nested = _readable_value(item, indent + 2)
                lines.append(f"{prefix}-")
                lines.append(nested)
            else:
                lines.append(f"{prefix}- {_scalar_text(item)}")
        return "\n".join(lines)
    return f"{prefix}{_scalar_text(value)}"


def _scalar_text(value):
    if isinstance(value, str):
        return value
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    return str(value)


def _leading_blanks(text):
    """The spaces and tabs opening a line, never crossing a newline."""
    return text[: len(text) - len(text.lstrip(" \t"))]


def _next_special(text, boundary):
    markers = (text.find("`"), text.find("*"), text.find("~"), text.find("["))
    indexes = [index for index in markers if 0 <= index < boundary]
    return min(indexes) if indexes else None


def _styled(text, params):
    if params is None:
        return f"\x1b[0m{text}"
    return f"\x1b[0;{params}m{text}"


def _bold(base_style):
    return "1" if base_style is None else f"1;{base_style}"


def _italic(base_style):
    return "3" if base_style is None else f"3;{base_style}"


def _strikethrough(base_style):
    return "9" if base_style is None else f"9;{base_style}"


def _terminal_width():
    try:
        return os.get_terminal_size().columns
    except OSError:
        return 80


def _fits_on_screen(text):
    try:
        size = os.get_terminal_size()
    except OSError:
        return False
    rows = sum(
        max(1, -(-len(line) // size.columns)) for line in text.split("\n")
    )
    return rows < size.lines


def _can_replace_output(stream):
    return callable(getattr(stream, "replace_output", None))


def display_xml(fragment, color, base_directory=None):
    with _XmlTerminalFilter(color, base_directory) as terminal_filter:
        terminal_filter.feed(fragment)


class StreamInterrupted(Exception):
    """The user abandoned a response while it was still streaming."""


def stream_response(response, prefix_log, color, cancel=None):
    def abandoned():
        return cancel is not None and cancel.is_cancelled

    wrote_text = False
    with _XmlTerminalFilter(color) as terminal_filter:
        while True:
            if abandoned():
                break
            try:
                delta = next(response)
            except StopIteration as completed:
                if wrote_text:
                    append_prefix(prefix_log, "\n")
                return completed.value
            # Checking after the delta arrives, and before showing it,
            # keeps text the user already abandoned off the screen.
            if abandoned():
                break
            wrote_text = True
            append_prefix(prefix_log, delta)
            terminal_filter.feed(delta)
        # Closing the generator unwinds its open HTTP response, so the
        # connection does not outlive the turn that abandoned it.
        response.close()
        if wrote_text:
            append_prefix(prefix_log, "\n")
    raise StreamInterrupted


def output_item_fragment(item):
    """The `prefix.log` fragment for one item of a completed response.

    Response text and reasoning summaries reach `prefix.log` while they
    stream, so those items are recorded already. A reasoning item with
    no summary streamed nothing to record, and gets an empty element so
    the transcript still shows an item exists and is resent.
    """
    kind = item.get("type")
    if kind == "message":
        return ALREADY_STREAMED
    if kind == "reasoning":
        if item.get("summary"):
            return ALREADY_STREAMED
        return "<reasoning></reasoning>"
    if kind == "function_call":
        return call_message(item.get("name", ""), item.get("arguments", ""))
    text = legal_xml_text(f"{kind} item")
    return f"<clive>{escape(text)}</clive>"


def call_message(name, arguments):
    return (
        f"<call name={quoteattr(name)}>"
        f"{escape(legal_xml_text(arguments))}</call>"
    )


def tool_call_message(name, output_text):
    results = _tool_results(output_text) if name == "fs" else None
    diff_fragment = _tool_diff_fragment(results)
    if diff_fragment is not None:
        return diff_fragment
    if name == "run":
        result = _json_object(output_text)
        if result is not None:
            return _run_tool_message(result)
    if name != "fs":
        readable = _readable_tool_output(output_text)
        text = escape(legal_xml_text(name))
        if readable:
            text += "\n" + escape(legal_xml_text(readable))
        return f"<clive>{text}</clive>"
    summary = _summarize_tool_output(results, output_text)
    text = escape(legal_xml_text(f"{name}: {summary}"))
    details = _tool_output_details(results)
    if details:
        text = f"{text}\n{details}"
    return f"<clive>{text}</clive>"


def _run_tool_message(result):
    status = _scalar_text(result.get("status"))
    exit_code = result.get("exit_code")
    summary = f"run: {status}"
    if isinstance(exit_code, int):
        summary += f" (exit {exit_code})"
    details = _tool_output_details([result])
    text = escape(legal_xml_text(summary))
    if details:
        text += f"\n{details}"
    return f"<clive>{text}</clive>"


def _json_object(text):
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _readable_tool_output(output_text):
    try:
        value = json.loads(output_text)
    except ValueError:
        return output_text[:400]
    return _readable_value(value)[:400]


def tool_call_display_message(name, arguments, output_text):
    """Render a tool result without echoing successful file reads.

    The complete result still goes into the transcript and conversation.
    The call already identifies every requested read, so repeating the file
    contents in the live terminal adds noise without adding status context.
    """
    if name != "fs":
        return tool_call_message(name, output_text)
    try:
        operations = json.loads(arguments)["ops"]
        payload = json.loads(output_text)
        results = payload["results"]
    except KeyError, TypeError, ValueError:
        return tool_call_message(name, output_text)
    read_keys = {
        operation["key"]
        for operation in operations
        if operation.get("op") == "read"
    }
    successful = {"ok", "unchanged", "changed"}
    visible = [
        result
        for result in results
        if result.get("key") not in read_keys
        or result.get("status") not in successful
    ]
    if len(visible) == len(results):
        return tool_call_message(name, output_text)
    if not visible:
        return None
    filtered = dict(payload)
    filtered["results"] = visible
    return tool_call_message(name, json.dumps(filtered))


def _tool_results(output_text):
    try:
        return json.loads(output_text)["results"]
    except KeyError, TypeError, ValueError:
        return None


def _tool_diff_fragment(results):
    if results is None:
        return None
    diffs = [
        result["diff"]
        for result in results
        if isinstance(result.get("diff"), str) and result["diff"]
    ]
    if not diffs:
        return None
    document = "".join(diffs)
    details = []
    for result in results:
        command_output = _command_result_reference(result)
        if command_output is not None:
            details.append(command_output)
        for file in result.get("files", ()):
            if file.get("status") not in {"failed", "conflict"}:
                continue
            reason = file.get("reason", file["status"])
            detail = f"{file['path']}: {reason}"
            details.append(escape(legal_xml_text(detail)))
        details.extend(_diagnostic_fragments(result))
        if result.get("diff"):
            continue
        if command_output is not None:
            continue
        payload = next(
            (
                result[field]
                for field in ("output", "content", "reason")
                if isinstance(result.get(field), str) and result[field]
            ),
            None,
        )
        if payload is not None:
            detail = f"{result['key']} {result['status']}\n{payload}"
            details.append(escape(legal_xml_text(detail)))
    suffix = ""
    if details:
        suffix = "\n" + "\n".join(details)
    escaped_diff = escape(legal_xml_text(document))
    return f"<clive><diff>{escaped_diff}</diff>{suffix}</clive>"


def _tool_output_details(results):
    if results is None:
        return ""
    details = []
    labels_results = len(results) > 1
    for result in results:
        command_output = _command_result_reference(result)
        if command_output is None:
            payload = next(
                (
                    result[field]
                    for field in ("output", "content", "diff", "reason")
                    if isinstance(result.get(field), str) and result[field]
                ),
                None,
            )
            parts = (
                [escape(legal_xml_text(payload))] if payload is not None else []
            )
        else:
            parts = [command_output]
        parts.extend(_diagnostic_fragments(result))
        if not parts:
            continue
        body = "\n".join(parts)
        if labels_results:
            label = escape(legal_xml_text(f"[{result['key']}]"))
            details.append(f"{label}\n{body}")
        else:
            details.append(body)
    return "\n".join(details)


def _command_result_reference(result):
    output_path = result.get("output_path")
    displayed_bytes = result.get("displayed_bytes")
    max_output_bytes = result.get("max_output_bytes")
    if not isinstance(output_path, str):
        return None
    if not isinstance(displayed_bytes, int) or displayed_bytes < 0:
        return None
    if not isinstance(max_output_bytes, int) or max_output_bytes < 0:
        return None
    return command_output_reference(
        output_path, displayed_bytes, max_output_bytes
    )


def _diagnostic_fragments(result):
    """Muted readable lines for whatever diagnostics a result carries.

    A patch result reports them keyed by path and a diagnostics op
    reports one list. Either can accompany a diff, which the display
    would otherwise show on its own.
    """
    diagnostics = result.get("diagnostics")
    if isinstance(diagnostics, dict):
        entries = [entry for group in diagnostics.values() for entry in group]
    elif isinstance(diagnostics, list):
        entries = diagnostics
    else:
        return []
    return [
        f'<span color="{DIAGNOSTIC_COLOR}">'
        f"{escape(legal_xml_text(_diagnostic_line(entry)))}</span>"
        for entry in entries
    ]


def _diagnostic_line(entry):
    location = entry["path"]
    span = entry["range"]
    if span is not None:
        start = span["start"]
        location = f"{location}:{start['line'] + 1}:{start['character'] + 1}"
    severity = SEVERITY_NAMES.get(entry["severity"], "note")
    code = entry["code"]
    label = f"{severity}[{code}]" if code else severity
    return f"{location} {label}: {entry['message']}"


def legal_xml_text(text):
    return "".join(
        character if character in "\t\n\r" or ord(character) >= 32 else "\ufffd"
        for character in text
    )


def _summarize_tool_output(results, output_text):
    if results is None:
        return output_text[:400]
    parts = []
    for result in results:
        status = result["status"]
        files = result.get("files")
        if files:
            status = ",".join(
                f"{file['path']}:{file['status']}" for file in files
            )
        parts.append(f"{result['key']} {status}")
    return "; ".join(parts)


def usage_meta_message(usage):
    input_tokens = usage["input_tokens"]
    output_tokens = usage["output_tokens"]
    details = usage["input_tokens_details"]
    cached_tokens = details["cached_tokens"]
    cache_write_tokens = details["cache_write_tokens"]
    cache_rate = 100 * cached_tokens / input_tokens if input_tokens else 0
    text = (
        f"input {input_tokens}; cached {cached_tokens} ({cache_rate:.1f}%); "
        f"cache write {cache_write_tokens}; output {output_tokens}"
    )
    return (
        '<clive meta="true"><span color="#FF69B4">'
        f"{escape(text)}</span></clive>"
    )


def render_meta_fragments(fragments, base_directory=None):
    for fragment in fragments:
        display_xml(fragment, color=True, base_directory=base_directory)


def render_jsonl_records(records):
    for record in records:
        item = json.loads(record)
        for content in item.get("content", ()):
            text = content.get("text")
            if isinstance(text, str) and text.lstrip().startswith((
                "<clive",
                "<developer",
                "<response",
                "<user",
            )):
                display_xml(text, color=True)


def tail_meta_log(meta_path):
    if meta_path.suffix == ".jsonl":
        _tail_jsonl(meta_path)
        return
    _tail_transcript(meta_path)


def replay_transcript(meta_path, color, stream):
    """Render one complete journal through the current display code."""
    remaining = meta_path.stat().st_size
    with meta_path.open("rb") as meta_log:
        document = meta_log.read(remaining).decode("utf-8", errors="replace")
    for fragment in _journal_fragments(document):
        if _hidden_journal_fragment(fragment):
            continue
        with _XmlTerminalFilter(
            color=color,
            base_directory=meta_path.parent,
            stream=stream,
        ) as terminal_filter:
            terminal_filter.feed(fragment)


def _hidden_journal_fragment(fragment):
    return fragment.startswith((
        '<clive display="false">',
        "<clive>Startup files read:",
    ))


def _journal_fragments(document):
    """Recover top-level records even after one contains malformed XML."""
    offset = 0
    while offset < len(document):
        match = _JOURNAL_ROOT.search(document, offset)
        if match is None:
            if document[offset:]:
                yield document[offset:]
            return
        if match.start() > offset and document[offset : match.start()].strip():
            yield document[offset : match.start()]
        name = match.group(1)
        if name == "command-output":
            marker = "/>"
        else:
            marker = f"</{name}>"
        end = document.find(marker, match.end())
        if end < 0:
            following = _JOURNAL_ROOT.search(document, match.end())
            if following is None:
                yield document[match.start() :]
                return
            end = following.start()
        else:
            end += len(marker)
            if document[end : end + 1] == "\n":
                end += 1
        yield document[match.start() : end]
        offset = end


def _tail_transcript(meta_path):
    """Replay a transcript, following it as it grows.

    The whole file feeds one parser rather than one parser per line: a
    fragment may span lines, and splitting on newlines cuts elements in
    half and renders the halves as raw text. Command output lives beside
    the transcript naming it, so names resolve from there.
    """
    with _XmlTerminalFilter(
        color=True, base_directory=meta_path.parent
    ) as terminal_filter:
        with meta_path.open(encoding="utf-8") as meta_log:
            while True:
                chunk = meta_log.read()
                if not chunk:
                    time.sleep(0.1)
                    continue
                terminal_filter.feed(chunk)


def _tail_jsonl(meta_path):
    pending = ""
    with meta_path.open(encoding="utf-8") as meta_log:
        while True:
            chunk = meta_log.read()
            if not chunk:
                time.sleep(0.1)
                continue
            pending += chunk
            while "\n" in pending:
                record, pending = pending.split("\n", maxsplit=1)
                render_jsonl_records((record,))


def _truecolor(value):
    if not isinstance(value, str) or len(value) != 7:
        return None
    if not value.startswith("#"):
        return None
    try:
        red = int(value[1:3], 16)
        green = int(value[3:5], 16)
        blue = int(value[5:7], 16)
    except ValueError:
        return None
    return f"38;2;{red};{green};{blue}"


def command_output_message(output_path, truncated):
    path = str(output_path)
    note = "Full command output" if truncated else "Command output"
    return (
        f"<clive>{note} written to "
        f'<ref type="file" path={quoteattr(path)}>{escape(path)}</ref>'
        "</clive>"
    )


def command_output_reference(output_path, displayed_bytes, max_output_bytes):
    """Point the transcript at the file holding a command's output.

    Terminal output is bytes, not text: it carries color, cursor motion
    and progress rewrites that no XML fragment can hold. Referring to
    the file keeps every one of those bytes and lets a replay reproduce
    the screen exactly, at the cost of the transcript no longer standing
    alone without its session directory.
    """
    output_path = Path(output_path)
    name = output_path.name
    if output_path.parent.name == COMMAND_OUTPUT_DIRECTORY:
        name = str(Path(COMMAND_OUTPUT_DIRECTORY) / name)
    return (
        f"<command-output path={quoteattr(name)} "
        f'max-bytes="{max_output_bytes}" bytes="{displayed_bytes}"/>'
    )


def command_output_text(base_directory, attributes):
    """The bytes a command showed, read back for a replay."""
    path = attributes.get("path")
    resolved = _confined_path(base_directory, path)
    if resolved is None or not resolved.is_file():
        return f"[command output unavailable: {path}]\n"
    data = resolved.read_bytes()
    limit = _displayed_bytes(attributes, len(data))
    text = data[:limit].decode("utf-8", errors="replace")
    if len(data) > limit:
        return f"{text}{truncation_marker(limit)}\n"
    return text


def _confined_path(base_directory, path):
    """Resolve a logged path, refusing to leave the session directory.

    A transcript can arrive from someone else, so a path it names is
    untrusted input rather than a location Clive chose.
    """
    if base_directory is None or not isinstance(path, str) or not path:
        return None
    candidate = Path(path)
    if candidate.is_absolute():
        return None
    base = Path(base_directory).resolve()
    resolved = (base / candidate).resolve()
    if not resolved.is_relative_to(base):
        return None
    return resolved


def _displayed_bytes(attributes, available):
    value = attributes.get("bytes")
    try:
        limit = int(value)
    except TypeError, ValueError:
        return available
    return available if limit < 0 else limit


def content_digest(data):
    """Identify bytes sent to the model compactly enough to read.

    A transcript that names only a path stops describing what was sent
    the moment that file changes, so instruction entries carry this
    instead of relying on the path alone.
    """
    return hashlib.sha256(data).hexdigest()[:DIGEST_LENGTH]


def startup_files_message(startup_files, tools):
    if not startup_files:
        return None
    lines = ["Startup files read:"]
    for item in startup_files:
        suffix = ""
        if item["instructions"]:
            suffix = f" (included in model instructions, {item['digest']})"
        lines.append(f"{item['path']}{suffix}")
    if tools:
        names = " ".join(sorted(tool["name"] for tool in tools))
        schema = json.dumps(tools, sort_keys=True, separators=(",", ":"))
        digest = content_digest(schema.encode("utf-8"))
        lines.append(f"Tools offered: {names} ({digest})")
    text = legal_xml_text("\n".join(lines))
    return f'<clive display="false">{escape(text)}</clive>'


def print_header(
    auth, session_directory, provider, model, color, release="0.1.0"
):
    title = style("CLIVE", f"1;{CYAN}", color)
    separator = style("/", LIGHT_GREY, color)
    release = style(release, LIGHT_GREY, color)
    print(f"{title} {separator} {release}")
    model_name = (
        f"{style(provider, CYAN, color)} {separator} "
        f"{style(model, GREEN, color)}"
    )
    print(f"{style('  model    ', LIGHT_GREY, color)}{model_name}")
    auth_status = "signed in" if auth.is_authenticated else "signed out"
    auth_color = GREEN if auth.is_authenticated else LIGHT_GREY
    print(
        f"{style('  auth     ', LIGHT_GREY, color)}"
        f"{style(auth_status, auth_color, color)}"
    )
    print(
        f"{style('  session  ', LIGHT_GREY, color)}"
        f"{style(str(session_directory), CYAN, color)}"
    )


def style(text, code, color):
    if not color:
        return text
    return f"\x1b[{code}m{text}\x1b[0m"


def prompt(color):
    if not color:
        return ""
    return f"\x01\x1b[{INPUT_BACKGROUND}m\x02"
