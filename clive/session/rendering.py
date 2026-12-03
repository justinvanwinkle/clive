import json
import os
import re
import sys
import textwrap
import time
from io import DEFAULT_BUFFER_SIZE
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit
from xml.parsers import expat
from xml.sax.saxutils import escape
from xml.sax.saxutils import quoteattr
from xml.sax.saxutils import unescape

from pygments import highlight
from pygments.formatters.terminal256 import TerminalTrueColorFormatter
from pygments.lexers import get_lexer_by_name
from pygments.token import Error
from pygments.util import ClassNotFound

from clive.constants import ACK_TOOL_NAME
from clive.constants import ACTIVE_STATUSES
from clive.constants import AIRC_TOOL_NAME
from clive.constants import ALREADY_STREAMED
from clive.constants import BULLET
from clive.constants import CALL_STYLE
from clive.constants import CHECKED_BOX
from clive.constants import CODE_FENCE_MARKER
from clive.constants import CODE_STYLE
from clive.constants import COMMAND_OUTPUT_DIRECTORY
from clive.constants import COPY_TOOL_NAME
from clive.constants import CYAN
from clive.constants import DONE_STYLE
from clive.constants import GREEN
from clive.constants import HEADING_STYLE
from clive.constants import HIGHLIGHT_BATCH_DIVISOR
from clive.constants import INLINE_LIMIT
from clive.constants import INPUT_BACKGROUND
from clive.constants import LIGHT_GREY
from clive.constants import LINK_STYLE
from clive.constants import LOCAL_PRESENTATION_VALUE
from clive.constants import MARKER_STYLE
from clive.constants import OSC_HYPERLINK_PREFIX
from clive.constants import OSC_HYPERLINK_SUFFIX
from clive.constants import OUTPUT_DISPLAY_FIELD
from clive.constants import OUTPUT_DISPLAY_REFERENCE
from clive.constants import PRESENTATION_ATTRIBUTE
from clive.constants import QUOTE_BAR
from clive.constants import QUOTE_STYLE
from clive.constants import REASONING_STYLE
from clive.constants import RETENTION_DECISION_MIN_TOKENS
from clive.constants import RETENTION_TOOL_NAME
from clive.constants import RIPGREP_TOOL_NAME
from clive.constants import RULE_STYLE
from clive.constants import STATUS_ACTIVE_COLOR
from clive.constants import STATUS_FAIL_COLOR
from clive.constants import STATUS_OK_COLOR
from clive.constants import SUCCESS_STATUSES
from clive.constants import SYSTEM_STYLE
from clive.constants import TOOL_ACTIVE_MARKER
from clive.constants import TOOL_FAIL_MARKER
from clive.constants import TOOL_OK_MARKER
from clive.constants import TOOL_RESULT_INDENT
from clive.constants import TOOL_STATUS_SEPARATOR
from clive.constants import UNCHECKED_BOX
from clive.constants import USER_STYLE
from clive.digests import content_digest
from clive.output_artifacts import capture_output
from clive.output_artifacts import read_output_metadata
from clive.output_artifacts import resolve_output_reference
from clive.providers.transcript import legal_xml_text
from clive.providers.transcript import TranscriptWriter
from clive.session.history import append_prefix
from clive.terminal.diff import render_unified_diff
from clive.terminal.output import PlainSessionOutput
from clive.terminal.output import write_command_bytes
from clive.terminal.table import could_be_delimiter
from clive.terminal.table import pipe_alignments
from clive.terminal.table import split_pipe_row
from clive.terminal.table import StreamingTable
from clive.terminal.width import character_width
from clive.tools.shell import truncation_marker
from clive.tools.tool import output_file_references
from clive.tools.tool import prepare_tool_result
from clive.tools.tool import render_invocation_line
from clive.tools.tool import safe_display_text
from clive.tools.tool import shell_join

_STYLE_PATTERN = re.compile(r"\x1b\[([0-9;]*)m")
_JOURNAL_ROOT_NAMES = (
    "response",
    "reasoning",
    "call",
    "clive",
    "user",
    "command-output",
    "supersede",
)
_JOURNAL_ROOT = re.compile(r"(?m)^<(" + "|".join(_JOURNAL_ROOT_NAMES) + r")\b")
_JOURNAL_ROOT_PREFIX_LIMIT = max(map(len, _JOURNAL_ROOT_NAMES)) + 2
# A call id is an opaque provider token, so an attribute holding one may
# be quoted either way and may carry an escaped quote.
_ATTRIBUTE = r"""(?:"([^"]*)"|'([^']*)')"""
_SUPERSEDE_ROOT = re.compile(rf"\A<supersede\s+call-id={_ATTRIBUTE}\s*>")
_FRAGMENT_CALL_ID = re.compile(rf"\A<clive[^>]*?\scall-id={_ATTRIBUTE}")
_ATTRIBUTE_ENTITIES = {"&quot;": '"', "&apos;": "'"}
# The call header displayed directly above already names the tool, and
# every batch runs sequentially, so neither belongs in the result.
_FS_PREAMBLE = re.compile(r"\A# fs\n\n- \*\*execution:\*\* [^\n]*\n")
_WORD = re.compile(r"\S+")
_WHITESPACE = re.compile(r"\s")
_URL_START = re.compile(r"[(<]*(?:https?://|mailto:)")
# A path holds no colon, so a trailing :N or :N:M is always a location.
_PATH_REFERENCE = re.compile(r"(?P<path>[^\s:]+)(?::\d+(?::\d+)?)?")
_PATH_EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,8}\Z")
_LINKED_LINE = re.compile(
    r"(?P<path>[^\s:#]+)(?::\d+(?::\d+)?|#L\d+(?:-L?\d+)?)"
)
_ELEMENT_STYLES = {
    "response": LIGHT_GREY,
    "user": USER_STYLE,
    "reasoning": REASONING_STYLE,
    "call": CALL_STYLE,
    "clive": SYSTEM_STYLE,
    "ref": f"4;{CYAN}",
}
_STATUS_MARKERS = {
    "active": (TOOL_ACTIVE_MARKER, STATUS_ACTIVE_COLOR),
    "success": (TOOL_OK_MARKER, STATUS_OK_COLOR),
}


class Element(NamedTuple):
    name: str
    style: str | None = None
    markdown: bool = False
    hyperlink: str | None = None


class XmlTerminalFilter:
    def __init__(
        self,
        color,
        pygments_style,
        base_directory=None,
        stream=None,
        tool_resolver=None,
        *,
        summarize_untrusted_legacy=False,
        trust_local_presentations=False,
    ):
        self._color = color
        self._base_directory = base_directory
        if stream is None:
            self._stream = PlainSessionOutput(sys.stdout)
        else:
            self._stream = stream
        self._elements = [Element("stream")]
        self._markdown = MarkdownStyler(_terminal_width(), pygments_style)
        self._last_character = None
        self._user_column = 0
        self._wrote_colored_text = False
        self._diff = None
        self._call = None
        self._call_name = ""
        self._tool_resolver = tool_resolver
        self._summarize_untrusted_legacy = summarize_untrusted_legacy
        self._trust_local_presentations = trust_local_presentations
        self._untrusted_legacy = False
        self._legacy_summary_shown = False
        self._hidden_depth = 0
        self._degraded = False
        self._discarding_marker = None
        self._discarding_tail = ""
        self._discarding_allow_resync = False
        self._pending_root = None
        self._root_prefix = ""
        self._unframed_notice_shown = False
        self._reset_parser()

    def _reset_parser(self):
        self._parser = expat.ParserCreate()
        self._parser.StartElementHandler = self._start_element
        self._parser.EndElementHandler = self._end_element
        self._parser.CharacterDataHandler = self._write_text
        self._parser.Parse("<stream>")

    def __enter__(self):
        return self

    def __exit__(self, error_type, _error, _traceback):
        if error_type is None:
            self.close()
        else:
            self._finish_output()

    def feed(self, fragment):
        if self._discarding_marker is not None:
            self._discard_malformed(fragment)
            return
        if self._degraded:
            self._write_raw(fragment)
            return
        if self._summarize_untrusted_legacy and len(self._elements) == 1:
            self._remember_root(fragment)
        try:
            self._parser.Parse(fragment)
        except expat.ExpatError:
            self._degrade(fragment)

    def _remember_root(self, fragment):
        if self._pending_root is not None:
            return
        following = fragment if self._root_prefix else fragment.lstrip()
        prefix = (self._root_prefix + following)[:_JOURNAL_ROOT_PREFIX_LIMIT]
        match = re.match(r"<([A-Za-z][\w.-]*)(?=[\s/>])", prefix)
        if match is not None:
            self._pending_root = match.group(1)
            self._root_prefix = ""
        elif len(prefix) < _JOURNAL_ROOT_PREFIX_LIMIT and re.fullmatch(
            r"<(?:[A-Za-z][\w.-]*)?", prefix
        ):
            self._root_prefix = prefix
        else:
            self._root_prefix = ""

    def close(self):
        if self._degraded or self._discarding_marker is not None:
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
        self._flush_markdown()
        self._close_hyperlinks()
        if self._diff is not None:
            self._write_styled("".join(self._diff))
            self._diff = None
        root = self._elements[1].name if len(self._elements) > 1 else None
        legacy = self._summarize_untrusted_legacy
        self._discarding_allow_resync = legacy and root is not None
        if self._hidden_depth:
            self._hidden_depth = 0
            self._discarding_allow_resync = False
            self._discarding_marker = "</clive>"
        elif self._call is not None:
            name = safe_display_text(self._call_name, "tool")
            self._write_styled(f"{name}: incomplete invocation\n")
            self._call = None
            self._discarding_marker = "</call>"
        elif root == "clive":
            self._write_styled("Tool result could not be displayed.\n")
            self._discarding_marker = "</clive>"
        elif legacy and root is not None:
            self._discarding_marker = f"</{root}>"
            end = fragment.find(self._discarding_marker)
            if (
                root == "response"
                and fragment.startswith("<response")
                and end >= 0
            ):
                self._write_raw(
                    legal_xml_text(
                        fragment[: end + len(self._discarding_marker)]
                    )
                )
            else:
                self._write_styled(
                    "Transcript fragment could not be displayed.\n"
                )
        elif legacy:
            self._write_styled("Transcript fragment could not be displayed.\n")
            root = self._pending_root
            if root is None:
                for match in re.finditer(r"<(\w[\w.-]*)(?=[\s/>])", fragment):
                    root = match.group(1)
            if root == "command-output":
                self._discarding_marker = "/>"
            elif root:
                self._discarding_marker = f"</{root}>"
            else:
                self._discarding_marker = "\n"
        else:
            self._degraded = True
            if fragment:
                reset = "\x1b[0m" if self._color else ""
                self._write_raw(f"{reset}{fragment}")
            return
        self._discard_malformed(fragment)

    def _discard_malformed(self, fragment):
        marker = self._discarding_marker
        assert marker is not None
        text = self._discarding_tail + fragment
        ending = text.find(marker)
        if self._discarding_allow_resync:
            next_root = _JOURNAL_ROOT.search(text, 1)
        else:
            next_root = None
        if next_root is not None and (ending < 0 or next_root.start() < ending):
            after = text[next_root.start() :]
        elif ending >= 0:
            after = text[ending + len(marker) :]
        else:
            keep = max(len(marker) - 1, len("<command-output") + 1)
            if len(text) > keep and text[-keep - 1] != "\n":
                self._discarding_tail = "x" + text[-keep:]
            else:
                self._discarding_tail = text[-keep:]
            return
        self._discarding_marker = None
        self._discarding_tail = ""
        self._discarding_allow_resync = False
        del self._elements[1:]
        self._untrusted_legacy = False
        self._legacy_summary_shown = False
        self._pending_root = None
        self._root_prefix = ""
        self._unframed_notice_shown = False
        self._reset_parser()
        if after:
            self.feed(after)

    def _start_element(self, name, attributes):
        if name == "stream":
            return
        if self._hidden_depth:
            self._hidden_depth += 1
            return
        at_root = len(self._elements) == 1
        if at_root:
            self._pending_root = name
            self._root_prefix = ""
            self._unframed_notice_shown = False
            self._untrusted_legacy = (
                self._summarize_untrusted_legacy
                and name not in _JOURNAL_ROOT_NAMES
                and name != "developer"
            )
            self._legacy_summary_shown = False
        if (
            self._summarize_untrusted_legacy
            and name == "clive"
            and attributes.get("display") == "false"
        ):
            self._hidden_depth = 1
            return
        self._flush_markdown()
        if name == "clive" and at_root:
            local = (
                self._trust_local_presentations
                and attributes.get(PRESENTATION_ATTRIBUTE)
                == LOCAL_PRESENTATION_VALUE
            )
            self._untrusted_legacy = (
                self._summarize_untrusted_legacy and not local
            )
            self._legacy_summary_shown = False
        hyperlink = None
        if name == "ref" and self._color and not self._untrusted_legacy:
            if attributes.get("type") == "url":
                hyperlink = _terminal_hyperlink_target(attributes.get("href"))
            elif attributes.get("type") == "file":
                hyperlink = _terminal_hyperlink_target(attributes.get("path"))
        parent = self._elements[-1]
        style_code = _ELEMENT_STYLES.get(name, parent.style)
        if name == "user":
            self._user_column = 0
        elif name == "call" and not self._untrusted_legacy:
            self._call_name = attributes.get("name", "")
            self._call = []
        elif name == "command-output":
            # Command bytes own their terminal styling.  Without a reset,
            # uncolored output inherits the surrounding XML element's color
            # during replay, even though it used the terminal default live.
            if self._color and parent.style is not None:
                self._write_raw("\x1b[0m")
            self._write_command_output(attributes)
        elif name == "span":
            style_code = _truecolor(attributes.get("color")) or style_code
        elif name == "diff" and self._color and not self._untrusted_legacy:
            self._diff = []
        markdown = attributes.get("markdown") == "true" or name in (
            "response",
            "reasoning",
        )
        if name == "span" and not markdown:
            markdown = any(
                element.name in ("response", "reasoning")
                for element in self._elements
            )
        self._elements.append(Element(name, style_code, markdown, hyperlink))
        if hyperlink is not None:
            self._write_raw(_hyperlink_open(hyperlink))

    def _end_element(self, name):
        if name == "stream":
            return
        if self._hidden_depth:
            self._hidden_depth -= 1
            if not self._hidden_depth:
                self._pending_root = None
            return
        self._flush_markdown()
        element = self._elements[-1]
        if element.hyperlink is not None:
            self._write_raw(_hyperlink_close())
        if len(self._elements) == 2:
            self._untrusted_legacy = False
            self._pending_root = None
        if name == "diff":
            if self._diff is not None:
                self._write_diff("".join(self._diff))
            self._diff = None
        elif name == "call":
            call = self._call
            if call is not None:
                arguments_text = "".join(call)
                tool = None
                if self._tool_resolver is not None:
                    tool = self._tool_resolver(self._call_name)
                try:
                    values = json.loads(arguments_text)
                except ValueError, RecursionError:
                    rendered = _call_display(self._call_name, None)
                else:
                    rendered = _compact_read_call(self._call_name, values)
                    if rendered is None:
                        if tool is None:
                            rendered = _call_display(self._call_name, values)
                        else:
                            rendered = tool.render_invocation(values)
                if self._color:
                    self._write_styled(rendered)
                else:
                    self._write_raw(_STYLE_PATTERN.sub("", rendered))
            self._call = None
        self._elements.pop()
        if name == "user" and self._color and self._last_character is not None:
            self._write_raw("\x1b[0m", last_character=self._last_character)

    def _write_text(self, text):
        if self._hidden_depth:
            return
        if (
            self._summarize_untrusted_legacy
            and len(self._elements) == 1
            and text.strip()
        ):
            if not self._unframed_notice_shown:
                self._unframed_notice_shown = True
                self._write_styled(
                    "Transcript fragment could not be displayed.\n"
                )
            return
        if self._untrusted_legacy:
            if text.strip() and not self._legacy_summary_shown:
                self._legacy_summary_shown = True
                self._write_styled(
                    "Tool result available in session history.\n"
                )
            return
        if self._diff is not None:
            self._diff.append(text)
            return
        if self._call is not None:
            self._call.append(text)
            return
        if not text:
            return
        self._display_text(text)

    def _display_text(self, text):
        if not self._color:
            self._write_raw(text)
            return
        if any(element.name == "user" for element in self._elements):
            self._write_user_text(text)
            return
        element = self._elements[-1]
        if element.markdown:
            self._perform(self._markdown.feed(text, element.style))
            return
        self._write_styled(text)

    def _perform(self, operations):
        for operation in operations:
            if operation[0] == "text":
                self._write_raw(operation[1])
                self._wrote_colored_text = True
            elif operation[0] == "table":
                self._redraw_table(*operation[1:])
            else:
                self._repaint(*operation[1:])

    def _redraw_table(self, previous, current, final):
        """Draw a Markdown table in place, or once at its end."""
        if self._stream.supports_replace_output:
            if current != previous:
                self._stream.replace_output(previous, current)
        elif final:
            self._write_raw(current)
        else:
            return
        self._wrote_colored_text = True
        self._last_character = "\n"

    def _repaint(self, previous, whole, fresh):
        """Rewrite a code block whose colors a later line changed."""
        # Repainting rewrites in place from the cursor, so a block that
        # has already scrolled off the top cannot be reached. Appending
        # what is new keeps the text, losing only the correction.
        if not self._stream.supports_replace_output or not _fits_on_screen(
            previous
        ):
            if fresh:
                self._write_raw(fresh)
                self._wrote_colored_text = True
            return
        self._stream.replace_output(previous, whole)
        self._wrote_colored_text = True
        self._last_character = "\n"

    def _flush_markdown(self):
        self._perform(self._markdown.flush(self._elements[-1].style))

    def _write_user_text(self, text):
        style = self._elements[-1].style
        if style != USER_STYLE:
            style = f"{USER_STYLE};{style}"
        rendered = [f"\x1b[0;{style}m"]
        columns = _terminal_width()
        for character in text:
            width = character_width(character)
            if character != "\n" and self._user_column + width > columns:
                # An explicit wrap lets the new row receive its background
                # before text. Erasing during a pending autowrap loses a cell.
                rendered.append("\n")
                self._user_column = 0
            if self._user_column == 0:
                rendered.append("\x1b[K")
            rendered.append(character)
            if character == "\n":
                self._user_column = 0
            else:
                self._user_column += width
        self._write_raw("".join(rendered), last_character=text[-1])
        self._wrote_colored_text = True

    def _write_styled(self, text):
        if not text:
            return
        if not self._color:
            self._write_raw(text)
            return
        style_code = self._elements[-1].style
        prefix = "\x1b[0m" if style_code is None else f"\x1b[{style_code}m"
        self._write_raw(f"{prefix}{text}", last_character=text[-1])
        self._wrote_colored_text = True

    def _write_diff(self, document):
        rendered = render_unified_diff(document, max_width=_terminal_width())
        self._write_raw(rendered, last_character=rendered[-1])
        self._wrote_colored_text = True

    def _write_raw(self, text, *, last_character=None):
        if not text:
            return
        print(text, end="", file=self._stream, flush=True)
        self._last_character = last_character or text[-1]

    def _write_command_output(self, attributes):
        supplied_path = safe_display_text(attributes.get("path"), "unknown")
        try:
            path = resolve_output_reference(
                self._base_directory, attributes.get("path")
            )
            exists = path is not None and path.is_file()
            if not self._color:
                if exists:
                    read_output_metadata(path)
                self._write_raw(f"[command output: {supplied_path}]\n")
                return
            if not exists:
                self._write_styled(
                    f"[command output unavailable: {supplied_path}]\n"
                )
                return
            limit = _displayed_bytes(attributes)
            capture = capture_output(path, kinds=("terminal",), prefix=limit)
            metadata = capture.metadata
            if capture.changed:
                shown_path = safe_display_text(str(path), "path unavailable")
                self._write_styled(
                    f"Content file: {shown_path} [provenance changed]\n"
                )
                return
            data = capture.data
            if data is None:
                kind = metadata.get("mime", metadata["output_kind"])
                shown_path = safe_display_text(str(path), "path unavailable")
                shown_kind = safe_display_text(kind, "unknown")
                self._write_styled(
                    f"Content file: {shown_path} [{shown_kind}]\n"
                )
                return
            if capture.more:
                assert limit is not None
                data += f"{truncation_marker(limit)}\n".encode()
        except (OSError, ValueError, RecursionError) as error:
            reason = safe_display_text(str(error), "metadata unavailable")
            self._write_styled(
                f"[command output error: {supplied_path}: {reason}]\n"
            )
            return
        if not write_command_bytes(self._stream, data):
            self._write_raw(f"[command output unavailable: {supplied_path}]\n")
            return
        if data:
            self._last_character = chr(data[-1])

    def _finish_output(self):
        self._close_hyperlinks()
        if self._color and self._wrote_colored_text:
            print("\x1b[0m", end="", file=self._stream, flush=True)
        if self._last_character not in (None, "\n"):
            print(file=self._stream)

    def _close_hyperlinks(self):
        for index in range(len(self._elements) - 1, 0, -1):
            element = self._elements[index]
            if element.hyperlink is not None:
                self._write_raw(_hyperlink_close())
                self._elements[index] = element._replace(hyperlink=None)


class FenceHighlight:
    def __init__(self, indent, marker, lexer, style):
        self._indent = indent
        self._marker = marker
        self._lexer = lexer
        self._style = style
        self._lines = []
        self._shown = 0
        self._lexed = 0
        self._displayed = []

    def is_closing_line(self, line):
        closing = line.removeprefix(self._indent).rstrip()
        return (
            line.startswith(self._indent)
            and closing.startswith(self._marker)
            and not closing.strip("`")
        )

    def append(self, line, newline):
        text = line.removeprefix(self._indent) + newline
        if not text:
            return None
        self._lines.append(text)
        if self._lexer is None:
            return ("text", _styled(text, CODE_STYLE))
        if len(self._lines) - self._lexed >= _highlight_batch(len(self._lines)):
            return self._highlight(closing=False)
        return None

    def close(self):
        if self._lexer is not None and self._lines:
            return self._highlight(closing=True)
        return None

    def _highlight(self, *, closing):
        source = "".join(self._lines)
        self._lexed = len(self._lines)
        lines = highlight_code(source, self._lexer, self._style).split("\n")
        # Once closed, an unclosed token is no longer a guess about the block.
        settled = (
            len(self._lines) if closing else _settled_lines(source, self._lexer)
        )
        reread = _joined(lines[: self._shown])
        # Repaint only when the visible colors, not token boundaries, changed.
        if not _renders_same("".join(self._displayed), reread):
            plain = "".join(self._lines[: self._shown])
            whole = _joined(lines[:settled])
            fresh = _joined(lines[self._shown : settled])
            self._displayed = [whole]
            self._shown = settled
            return ("repaint", plain, whole, fresh)
        if settled <= self._shown:
            return None
        text = _joined(lines[self._shown : settled])
        self._shown = settled
        self._displayed.append(text)
        return ("text", text)


class MarkdownStyler:
    def __init__(self, width, pygments_style):
        self._width = width
        self._pygments_style = pygments_style
        self._pending = ""
        self._at_line_start = True
        self._fence = None
        # An open pipe table, its source lines, and the styled text last
        # drawn for it.
        self._table = None
        self._table_source = []
        self._table_shown = ""
        self._output = []
        self._ops = []
        # A blockquote colors the rest of its line, overriding the style
        # the surrounding element asked for.
        self._line_style = None

    def feed(self, text, base_style):
        """Style what is resolvable, keeping ambiguous tails pending.

        Returns ordered operations: ("text", styled) to append,
        ("repaint", previous, whole, fresh) to rewrite a code block whose
        colors changed, falling back to appending fresh if the terminal
        cannot rewrite, and ("table", previous, current, final) to redraw
        a pipe table in place, or, where the terminal cannot rewrite, to
        append current once final is true. Order matters, so callers must
        apply them in turn.
        """
        self._pending += text
        return self._drain(base_style, final=False)

    def flush(self, base_style):
        """Resolve pending text as if the input ended here."""
        return self._drain(base_style, final=True)

    def _drain(self, base_style, final):
        self._output = []
        self._ops = []
        progressing = True
        while self._pending and progressing:
            if self._fence is not None:
                progressing = self._fence_line(self._fence, final)
            elif self._at_line_start:
                progressing = self._line_start(base_style, final)
            else:
                style_code = self._line_style or base_style
                progressing = self._inline(style_code, final)
        if final and self._table is not None:
            self._end_table(base_style)
        self._close_text()
        return self._ops

    def _close_text(self):
        """Seal the text written so far so a repaint can follow it."""
        if self._output:
            self._ops.append(("text", "".join(self._output)))
            self._output.clear()

    def _fence_line(self, fence, final):
        line, newline, rest = self._pending.partition("\n")
        if not newline and not final:
            return False
        self._pending = rest
        closing = fence.is_closing_line(line)
        operation = fence.close() if closing else fence.append(line, newline)
        if operation is not None:
            if operation[0] == "text":
                self._output.append(operation[1])
            else:
                self._close_text()
                self._ops.append(operation)
        if closing:
            self._fence = None
            self._output.append("\n")
        return True

    def _line_start(self, base_style, final):
        if self._table is not None:
            return self._table_line(base_style, final)
        indent = _leading_blanks(self._pending)
        if len(indent) == len(self._pending):
            if not final:
                return False
            self._emit_plain(indent, base_style)
            self._pending = ""
            return True
        rest = self._pending[len(indent) :]
        handled = self._try_fence(indent, rest, final)
        if handled is None:
            handled = self._try_table(rest, base_style, final)
        if handled is None:
            handled = self._try_heading(rest, final)
        if handled is None:
            handled = self._try_rule(rest, final)
        if handled is None:
            handled = self._try_task(indent, rest, base_style, final)
        if handled is None:
            handled = self._try_bullet(indent, rest, base_style, final)
        if handled is None:
            handled = self._try_ordered(indent, rest, base_style, final)
        if handled is None:
            handled = self._try_quote(indent, rest, base_style, final)
        if handled is not None:
            return handled
        self._at_line_start = False
        return True

    def _try_fence(self, indent, rest, final):
        if not rest.startswith("`"):
            return None
        if rest.startswith(CODE_FENCE_MARKER):
            info, newline, tail = rest.partition("\n")
            if not newline and not final:
                return False
            self._pending = tail
            marker = info[: len(info) - len(info.lstrip("`"))]
            self._fence = FenceHighlight(
                indent, marker, _fence_lexer(info), self._pygments_style
            )
            return True
        # One or two backticks at a line start may still grow into a
        # fence marker with more input.
        if rest in ("`", "``") and not final:
            return False
        return None

    def _try_table(self, rest, base_style, final):
        # Requiring the header to open with a pipe decides at the first
        # character whether a line may be a table, so every other line
        # still streams as it arrives.
        if not rest.startswith("|"):
            return None
        header, newline, tail = self._pending.partition("\n")
        if not newline:
            return None if final else False
        delimiter, delimiter_newline, body = tail.partition("\n")
        if not delimiter_newline and not final:
            return False if could_be_delimiter(delimiter) else None
        columns = split_pipe_row(header)
        alignments = pipe_alignments(delimiter)
        if alignments is None or len(alignments) != len(columns):
            return None
        self._pending = body
        self._table = StreamingTable(
            max_width=self._width, columns=columns, alignments=alignments
        )
        self._table_source = [f"{header}\n", f"{delimiter}{delimiter_newline}"]
        self._table_shown = ""
        self._draw_table(base_style, final=False)
        return True

    def _table_line(self, base_style, final):
        line, newline, rest = self._pending.partition("\n")
        if not newline and not final:
            return False
        if "|" not in line:
            # This line belongs to whatever follows the table.
            self._end_table(base_style)
            return True
        self._pending = rest
        self._table_source.append(f"{line}{newline}")
        table = self._table
        assert table is not None
        table.append_row(split_pipe_row(line))
        self._draw_table(base_style, final=False)
        return True

    def _end_table(self, base_style):
        self._draw_table(base_style, final=True)
        self._table = None
        self._table_source = []
        self._table_shown = ""

    def _draw_table(self, base_style, *, final):
        table = self._table
        if table is None:
            return
        try:
            current = _styled(f"{table.render()}\n", base_style)
        except ValueError:
            # Too many columns for the terminal: show the source lines
            # instead, and let later lines render as ordinary text.
            source = "".join(self._table_source)
            if not source.endswith("\n"):
                source += "\n"
            current = _styled(source, base_style)
            final = True
            self._table = None
            self._table_source = []
        self._close_text()
        self._ops.append(("table", self._table_shown, current, final))
        self._table_shown = current

    def _try_heading(self, rest, final):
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
        self._output.append(_styled(f"{text}{newline}", HEADING_STYLE))
        self._at_line_start = bool(newline)
        return True

    def _try_rule(self, rest, final):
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
        self._output.append(_styled(f"{rule}{newline}", RULE_STYLE))
        self._at_line_start = bool(newline)
        return True

    def _try_task(self, indent, rest, base_style, final):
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
        self._emit_plain(indent, base_style)
        self._output.append(_styled(box, DONE_STYLE if checked else base_style))
        self._consume_marker(rest, 5, base_style)
        return True

    def _try_bullet(self, indent, rest, base_style, final):
        if rest[0] not in "-*+":
            return None
        if len(rest) < 2:
            return None if final else False
        if rest[1] not in " \n":
            return None
        self._emit_plain(indent, base_style)
        self._output.append(_styled(BULLET, MARKER_STYLE))
        self._consume_marker(rest, 1, base_style)
        return True

    def _try_ordered(self, indent, rest, base_style, final):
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
        self._emit_plain(indent, base_style)
        self._output.append(_styled(f"{rest[:digits]}.", MARKER_STYLE))
        self._consume_marker(rest, digits + 1, base_style)
        return True

    def _try_quote(self, indent, rest, base_style, final):
        if rest[0] != ">":
            return None
        # The separating space decides how much of the marker to drop.
        if len(rest) < 2 and not final:
            return False
        self._emit_plain(indent, base_style)
        self._output.append(_styled(QUOTE_BAR, QUOTE_STYLE))
        self._line_style = QUOTE_STYLE
        self._pending = rest[2:] if rest[1:2] == " " else rest[1:]
        self._at_line_start = False
        return True

    def _consume_marker(self, rest, size, base_style):
        """Drop a line marker, keeping one separating space if present."""
        if rest[size] == " ":
            self._emit_plain(" ", base_style)
            size += 1
        self._pending = rest[size:]
        self._at_line_start = False

    def _inline(self, base_style, final):
        pending = self._pending
        newline = pending.find("\n")
        boundary = len(pending) if newline < 0 else newline
        special = _next_special(pending, boundary)
        stop = boundary if special is None else special
        if special is not None and _URL_START.match(
            pending, _word_start(pending, special)
        ):
            # A marker character inside a bare URL belongs to the URL.
            space = _WHITESPACE.search(pending, special, boundary)
            stop = boundary if space is None else space.start()
        if stop == newline:
            self._emit_words(pending[: newline + 1], base_style)
            self._pending = pending[newline + 1 :]
            self._at_line_start = True
            self._line_style = None
            return True
        if stop == len(pending) and not final:
            return self._emit_settled_words(base_style)
        if stop > 0:
            self._emit_words(pending[:stop], base_style)
            self._pending = pending[stop:]
            return True
        if pending[0] == "`":
            return self._code_span(base_style, final)
        if pending[0] == "[":
            return self._link(base_style, final)
        if pending[0] == "~":
            return self._strike(base_style, final)
        return self._emphasis(base_style, final)

    def _link(self, base_style, final):
        pending = self._pending
        newline = pending.find("\n")
        limit = len(pending) if newline < 0 else newline
        label_end = pending.find("]")
        target_end = pending.find(")", label_end + 2)
        is_link = (
            0 < label_end < limit
            and pending[label_end + 1 : label_end + 2] == "("
            and 0 < target_end < limit
        )
        if not is_link:
            return self._literal("[", base_style, final)
        label = pending[1:label_end]
        target = _link_target(pending[label_end + 2 : target_end])
        self._output.append(_terminal_hyperlink(label, target))
        self._pending = pending[target_end + 1 :]
        return True

    def _strike(self, base_style, final):
        pending = self._pending
        # A lone tilde may still grow into a strikethrough marker.
        if pending == "~" and not final:
            return False
        if not pending.startswith("~~"):
            return self._literal("~", base_style, final)
        struck = _with_attribute("9", base_style)
        return self._paired("~~", struck, base_style, final)

    def _literal(self, marker, base_style, final):
        """Emit an unmatched marker as text once it cannot open a span."""
        pending = self._pending
        if "\n" not in pending and not final and len(pending) <= INLINE_LIMIT:
            return False
        self._emit_plain(marker, base_style)
        self._pending = pending[len(marker) :]
        return True

    def _code_span(self, base_style, final):
        pending = self._pending
        close = pending.find("`", 1)
        newline = pending.find("\n")
        if close < 0 or (0 <= newline < close):
            return self._literal("`", base_style, final)
        content = pending[1:close]
        if not content:
            self._emit_plain("``", base_style)
            self._pending = pending[close + 1 :]
            return True
        # Models commonly write a file reference as a code span, so a span
        # holding exactly one existing path links like a bare reference.
        target = _path_reference_target(content)
        if target is None:
            self._output.append(_styled(content, CODE_STYLE))
        else:
            styled = _styled(content, f"4;{CODE_STYLE}")
            self._output.append(_hyperlinked(styled, target))
        self._pending = pending[close + 1 :]
        return True

    def _emphasis(self, base_style, final):
        pending = self._pending
        # A lone asterisk may still grow into a bold marker.
        if pending == "*" and not final:
            return False
        if pending.startswith("**"):
            bold = _with_attribute("1", base_style)
            return self._paired("**", bold, base_style, final)
        italic = _with_attribute("3", base_style)
        return self._paired("*", italic, base_style, final)

    def _paired(self, marker, params, base_style, final):
        pending = self._pending
        size = len(marker)
        close = pending.find(marker, size + 1)
        newline = pending.find("\n")
        if close < 0 or (0 <= newline < close):
            return self._literal(marker, base_style, final)
        content = pending[size:close]
        if content[0].isspace() or content[-1].isspace():
            self._emit_plain(marker, base_style)
            self._pending = pending[size:]
            return True
        self._output.append(_styled(content, params))
        self._pending = pending[close + size :]
        return True

    def _emit_settled_words(self, base_style):
        """Emit the complete words of an unterminated plain run.

        The last word may still grow into a path or URL reference, so it
        waits for the character that ends it, up to the inline limit.
        """
        pending = self._pending
        start = _word_start(pending, len(pending))
        overlong = len(pending) - start > INLINE_LIMIT
        if start == 0 and not overlong:
            return False
        self._emit_words(pending[:start], base_style)
        if overlong:
            self._emit_plain(pending[start:], base_style)
            start = len(pending)
        self._pending = pending[start:]
        return True

    def _emit_words(self, text, base_style):
        """Emit complete words, linking bare URLs and existing paths."""
        plain_start = 0
        for word in _WORD.finditer(text):
            reference = _word_reference(word.group())
            if reference is None:
                continue
            offset, label, target = reference
            label_start = word.start() + offset
            self._emit_plain(text[plain_start:label_start], base_style)
            self._output.append(
                _hyperlinked(_styled(label, LINK_STYLE), target)
            )
            plain_start = label_start + len(label)
        self._emit_plain(text[plain_start:], base_style)

    def _emit_plain(self, text, base_style):
        if text:
            self._output.append(_styled(text, base_style))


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


def highlight_code(source, lexer, pygments_style):
    if pygments_style is None:
        formatter = TerminalTrueColorFormatter()
    else:
        formatter = TerminalTrueColorFormatter(style=pygments_style)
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


def _call_display(name, values):
    if name in {ACK_TOOL_NAME, AIRC_TOOL_NAME}:
        return ""
    if not isinstance(values, dict):
        return _flat_call(
            name, name, {"arguments": "invalid"}, {}, background=False
        )
    if name == RETENTION_TOOL_NAME:
        if values.get("disposition") != "summarize":
            return ""
        summary = values.get("summary")
        if not isinstance(summary, str) or not summary:
            return ""
        return f"{_styled(safe_display_text(summary), LIGHT_GREY)}\n"
    expectation = values.get("expect")
    if not isinstance(expectation, dict):
        expectation = {"invalid": True} if expectation is not None else {}
    background = values.get("background") is True
    if name == "run":
        command = values.get("command")
        if isinstance(command, list) and all(
            isinstance(argument, str) for argument in command
        ):
            domain = {}
            if "cwd" in values:
                domain["cwd"] = values["cwd"]
            return _flat_call(
                values.get("key", name),
                shell_join(command),
                domain,
                expectation,
                background,
                safe_command=True,
            )
    if name == "fs":
        operations = values.get("ops")
        if isinstance(operations, list):
            return "".join(
                _flat_operation(operation, expectation, background)
                for operation in operations
            )
    command = "grep" if name == RIPGREP_TOOL_NAME else name
    domain = {
        key: value
        for key, value in values.items()
        if key not in ("key", "expect", "background")
    }
    if name == COPY_TOOL_NAME and isinstance(domain.get("text"), str):
        domain["text_bytes"] = len(domain.pop("text").encode("utf-8"))
    return _flat_call(
        values.get("key", name), command, domain, expectation, background
    )


def _compact_read_call(name, arguments):
    """Show exploratory calls without resource limits or full argument lists."""
    if not isinstance(arguments, dict) or arguments.get("background") is True:
        return None
    if not isinstance(arguments.get("expect", {}), dict):
        return None
    if name == RIPGREP_TOOL_NAME:
        pattern = arguments.get("pattern")
        if isinstance(pattern, str) and pattern:
            domain = {"pattern": pattern}
            if "paths" in arguments:
                domain["paths"] = arguments["paths"]
            return _flat_call(
                arguments.get("key", name), "grep", domain, {}, background=False
            )
    if name != "fs" or not _read_only_fs(arguments):
        return None
    operations = arguments["ops"]
    if len(operations) > 1:
        return _flat_call(
            "inspect",
            "read/glob",
            {"count": len(operations)},
            {},
            background=False,
        )
    operation = operations[0]
    domain = {
        key: operation[key]
        for key in ("path", "pattern", "start_line", "end_line", "head", "tail")
        if key in operation
    }
    return _flat_call(
        operation.get("key", "inspect"),
        operation["op"],
        domain,
        {},
        background=False,
    )


def _flat_operation(operation, expectation, background):
    if not isinstance(operation, dict):
        return _flat_call("?", "fs", {}, expectation, background)
    domain = {
        key: value
        for key, value in operation.items()
        if key not in ("key", "op", "document")
    }
    if operation.get("op") == "patch":
        document = operation.get("document")
        if isinstance(document, str):
            domain["paths"] = ",".join(
                re.findall(
                    r"(?m)^\*\*\* (?:Add|Update|Delete) File: (.+)$", document
                )
            )
    return _flat_call(
        operation.get("key", "?"),
        operation.get("op", "fs"),
        domain,
        expectation,
        background,
    )


def _flat_call(
    key, command, domain, expectation, background, *, safe_command=False
):
    shown = command if safe_command else safe_display_text(command, "tool")
    resources = (
        [("expect", "invalid")] if expectation.get("invalid") is True else []
    )
    resources.extend(
        (name, expectation[name])
        for name in ("expected_lines", "expected_bytes", "expected_time")
        if name in expectation
    )
    return render_invocation_line(
        key, shown, domain.items(), resources, background
    )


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


def _word_start(text, end):
    """Where the whitespace-delimited word ending at end begins."""
    head = text[:end]
    if not head or head[-1].isspace():
        return end
    return end - len(head.rsplit(None, 1)[-1])


def _word_reference(word):
    """Locate a bare URL or existing path reference inside one word.

    Returns (offset, label, target) with the label's offset in the word
    and its terminal hyperlink target, or None. Edge punctuation stays
    outside the label so prose around a reference reads normally.
    """
    core = word.lstrip("(<")
    offset = len(word) - len(core)
    if _URL_START.match(core):
        label = _url_label(core)
        target = _terminal_hyperlink_target(label)
    else:
        label = core.rstrip(")>,;:.")
        target = _path_reference_target(label)
    if target is None:
        return None
    return offset, label, target


def _url_label(text):
    """A bare URL without the sentence punctuation that follows it."""
    while text and (
        text[-1] in ".,;:!?>"
        or (text[-1] == ")" and text.count(")") > text.count("("))
    ):
        text = text[:-1]
    return text


def _path_reference_target(reference):
    """The file: target of an existing `path`, `path:N`, or `path:N:M`."""
    match = _PATH_REFERENCE.fullmatch(reference)
    if match is None or not _is_path_candidate(match["path"]):
        return None
    if not os.path.exists(match["path"]):
        return None
    return _terminal_hyperlink_target(match["path"])


def _is_path_candidate(path):
    has_shape = "/" in path or _PATH_EXTENSION.search(path) is not None
    return has_shape and any(character.isalnum() for character in path)


def _link_target(target):
    """A Markdown link target with any line suffix removed from a path."""
    match = _LINKED_LINE.fullmatch(target)
    if match is None or not _is_path_candidate(match["path"]):
        return target
    return match["path"]


def _terminal_hyperlink(label, target):
    target = _terminal_hyperlink_target(target)
    styled = _styled(label, LINK_STYLE)
    if target is None:
        return styled
    return _hyperlinked(styled, target)


def _hyperlinked(styled, target):
    return f"{_hyperlink_open(target)}{styled}{_hyperlink_close()}"


def _has_control_character(text):
    return any(
        ord(character) < 32 or ord(character) == 127 for character in text
    )


def _terminal_hyperlink_target(value):
    if not isinstance(value, str) or not value:
        return None
    if _has_control_character(value):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    local_file = parsed.path and parsed.netloc in {"", "localhost"}
    if not any(character.isspace() for character in value) and (
        (parsed.scheme in {"http", "https"} and parsed.netloc)
        or (parsed.scheme == "mailto" and parsed.path)
        or (parsed.scheme == "file" and local_file)
    ):
        return value
    if parsed.scheme or value.startswith("#"):
        return None
    try:
        return Path(value).absolute().as_uri()
    except OSError, UnicodeError, ValueError:
        return None


def _hyperlink_open(target):
    return f"{OSC_HYPERLINK_PREFIX}{target}{OSC_HYPERLINK_SUFFIX}"


def _hyperlink_close():
    return f"{OSC_HYPERLINK_PREFIX}{OSC_HYPERLINK_SUFFIX}"


def _styled(text, params):
    if params is None:
        return f"\x1b[0m{text}"
    return f"\x1b[0;{params}m{text}"


def _with_attribute(attribute, base_style):
    """Add one SGR attribute, such as 1 for bold, to a base style."""
    return attribute if base_style is None else f"{attribute};{base_style}"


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


def display_xml(
    fragment,
    color,
    pygments_style,
    base_directory=None,
    tool_resolver=None,
    *,
    output=None,
):
    with XmlTerminalFilter(
        color,
        pygments_style,
        base_directory,
        stream=output,
        tool_resolver=tool_resolver,
    ) as terminal_filter:
        terminal_filter.feed(fragment)


class ResponsePresentation:
    def __init__(
        self,
        prefix_log,
        color,
        pygments_style,
        *,
        tool_resolver=None,
        display=True,
        output=None,
    ):
        self._prefix_log = prefix_log
        self._transcript = TranscriptWriter()
        self._wrote_text = False
        self._terminal = None
        if display:
            self._terminal = XmlTerminalFilter(
                color,
                pygments_style,
                stream=output,
                tool_resolver=tool_resolver,
            )

    def __enter__(self):
        return self

    def accept(self, event):
        delta = self._transcript.format(event)
        if delta:
            self._wrote_text = True
            self._write(delta)

    def _write(self, delta):
        append_prefix(self._prefix_log, delta)
        if self._terminal is not None:
            self._terminal.feed(delta)

    def __exit__(self, exc_type, exc_value, traceback):
        closing = self._transcript.close()
        if closing:
            self._write(closing)
        if self._wrote_text:
            append_prefix(self._prefix_log, "\n")
        if self._terminal is not None:
            self._terminal.close()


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
    text = legal_xml_text(f"{safe_display_text(kind, 'unknown')} item")
    return mark_local_presentation(f"<clive>{escape(text)}</clive>")


def call_message(name, arguments):
    return (
        f"<call name={quoteattr(name)}>"
        f"{escape(legal_xml_text(arguments))}</call>"
    )


def tool_call_message(name, output_text, path_display=None, call_id=None):
    """One tool result, with long fixed roots shown as their sigils."""
    message = _tool_call_fragment(name, output_text)
    return _addressed(message, call_id, path_display)


def _addressed(fragment, call_id, path_display):
    """Name the call one result fragment answers, and shorten its paths.

    A transcript fragment is otherwise unaddressable, so nothing written
    later can say which result it replaces.
    """
    if fragment is None:
        return None
    if call_id and fragment.startswith("<clive"):
        end = fragment.index(">")
        attribute = f" call-id={quoteattr(call_id)}"
        fragment = f"{fragment[:end]}{attribute}{fragment[end:]}"
    if path_display is None:
        return fragment
    return path_display.shorten(fragment)


def _tool_call_fragment(name, output_text):
    if name == "fs":
        text = escape(legal_xml_text(_fs_result_markdown(output_text)))
        return f'<clive markdown="true">{text}</clive>'
    lines = []
    try:
        value = json.loads(output_text)
    except ValueError, RecursionError:
        readable = output_text[:400]
    else:
        if isinstance(value, dict):
            if name == "run":
                return _run_tool_message(value)
            summary = _result_summary(name, value)
            if summary is not None:
                lines.append(_status_line(*summary))
        readable = _readable_tool_output(name, value)
    if readable:
        lines.append(escape(legal_xml_text(_indented(readable))))
    if not lines:
        lines.append(escape(legal_xml_text(f"{TOOL_RESULT_INDENT}{name}")))
    body = "\n".join(lines)
    return f"<clive>{body}</clive>"


def _fs_result_markdown(output_text):
    return _FS_PREAMBLE.sub("", output_text, count=1).lstrip("\n")


def _result_summary(name, result):
    """The status a result states, as (state, text), or None."""
    if name == RIPGREP_TOOL_NAME:
        matches = result.get("matches")
        if isinstance(matches, list):
            label = "match" if len(matches) == 1 else "matches"
            truncated = ", truncated" if result.get("truncated") else ""
            return "success", f"{len(matches)} {label}{truncated}"
    status = result.get("status")
    if isinstance(status, str):
        if status in ACTIVE_STATUSES:
            return "active", status
        state = "success" if status in SUCCESS_STATUSES else "failure"
        return state, status
    return None


def _status_line(state, text):
    failure = (TOOL_FAIL_MARKER, STATUS_FAIL_COLOR)
    marker, color = _STATUS_MARKERS.get(state, failure)
    body = escape(legal_xml_text(f"{TOOL_RESULT_INDENT}{marker} {text}"))
    return f'<span color="{color}">{body}</span>'


def _indented(text):
    return "\n".join(f"{TOOL_RESULT_INDENT}{line}" for line in text.split("\n"))


def _run_tool_message(result):
    status = _scalar_text(result.get("status"))
    exit_code = result.get("exit_code")
    parts = [status]
    if isinstance(exit_code, int):
        parts.append(f"exit {exit_code}")
    elapsed = result.get("elapsed_ms")
    if isinstance(elapsed, int):
        parts.append(_elapsed_text(elapsed))
    if status in ACTIVE_STATUSES:
        state = "active"
    else:
        succeeded = status in SUCCESS_STATUSES and exit_code in (0, None)
        state = "success" if succeeded else "failure"
    details = _tool_output_details(result)
    text = _status_line(state, TOOL_STATUS_SEPARATOR.join(parts))
    if details:
        text += f"\n{details}"
    return f"<clive>{text}</clive>"


def _elapsed_text(milliseconds):
    if milliseconds < 1000:
        return f"{milliseconds}ms"
    return f"{milliseconds / 1000:.1f}s"


def _json_object(text):
    try:
        value = json.loads(text)
    except ValueError, RecursionError:
        return None
    return value if isinstance(value, dict) else None


def _readable_tool_output(name, value):
    if name == RIPGREP_TOOL_NAME:
        compact = _ripgrep_output(value)
        if compact is not None:
            return compact[:400]
    if name == "ps":
        processes = _ps_output(value)
        if processes is not None:
            return processes
    # The call line already states a decision that succeeded. An error is
    # stated nowhere else, so it still has to be shown.
    if (
        name == RETENTION_TOOL_NAME
        and isinstance(value, dict)
        and "error" not in value
    ):
        return ""
    return json.dumps(value, ensure_ascii=False, indent=2)[:400]


def _ps_output(value):
    if not isinstance(value, dict):
        return None
    jobs = value.get("jobs")
    if not isinstance(jobs, list):
        return None
    if not jobs:
        return "No background jobs."
    rows = []
    for job in jobs:
        if not isinstance(job, dict):
            return None
        elapsed = job.get("elapsed_seconds")
        if isinstance(elapsed, int | float):
            elapsed_text = f"{elapsed:.3f}s"
        else:
            elapsed_text = "?"
        output_bytes = job.get("output_bytes")
        bytes_text = str(output_bytes) if isinstance(output_bytes, int) else "?"
        rows.append((
            _ps_text(job.get("id")),
            _ps_text(job.get("name")),
            _ps_text(job.get("status")),
            elapsed_text,
            bytes_text,
            _ps_text(job.get("output_file")),
            _ps_text(job.get("command")),
        ))
    return "\n".join(job_table_lines(rows))


def job_table_lines(rows):
    headings = (
        "ID",
        "NAME",
        "STATUS",
        "ELAPSED",
        "BYTES",
        "OUTPUT FILE",
        "COMMAND",
    )
    table = [headings, *rows]
    widths = [max(map(len, column)) for column in zip(*table, strict=True)]
    for row in table:
        leading = [
            value.ljust(width)
            for value, width in zip(row[:-1], widths[:-1], strict=True)
        ]
        yield "  ".join([*leading, row[-1]])


def _ps_text(value):
    if not isinstance(value, str):
        return ""
    shown = safe_display_text(value, "")
    return value if shown == value.strip() else shown


def _ripgrep_output(value):
    if not isinstance(value, dict):
        return None
    matches = value.get("matches")
    if not isinstance(matches, list):
        return None
    lines = []
    for match in matches:
        if not isinstance(match, dict):
            return None
        path = match.get("path")
        line = match.get("line")
        column = match.get("column")
        text = match.get("text")
        if not (
            isinstance(path, str)
            and isinstance(line, int)
            and isinstance(column, int)
            and isinstance(text, str)
        ):
            return None
        lines.append(f"{path}:{line}:{column}:{text.rstrip()}")
    return "\n".join(lines)


def tool_result_display(
    tool, arguments, result, *, path_display=None, detail_path=None
):
    presentation, _model_output = prepare_tool_result(
        tool, arguments, result, compact=True, detail_path=detail_path
    )
    return _addressed(presentation.render(), None, path_display)


def tool_call_display_message(
    name, output_text, path_display=None, call_id=None, arguments=None
):
    """Render a result read from an older transcript without metadata."""
    if name == RETENTION_TOOL_NAME:
        result = _json_object(output_text)
        if result is not None and result.get("status") in {"keep", "summarize"}:
            return None
    if name == ACK_TOOL_NAME:
        value = _json_object(output_text)
        if value is not None:
            error = value.get("error")
            if error:
                message = f"ack: error: {safe_display_text(error)}"
                return _addressed(
                    f"<clive>{escape(legal_xml_text(message))}</clive>",
                    call_id,
                    path_display,
                )
            unknown = value.get("unknown")
            if isinstance(unknown, list) and unknown:
                jobs = ", ".join(safe_display_text(item) for item in unknown)
                acknowledged = value.get("acknowledged")
                message = ""
                if isinstance(acknowledged, list) and acknowledged:
                    names = ", ".join(
                        safe_display_text(item) for item in acknowledged
                    )
                    message = f"Acknowledged: {names}\n"
                message += f"Unknown completed job IDs: {jobs}"
                return _addressed(
                    f"<clive>{escape(legal_xml_text(message))}</clive>",
                    call_id,
                    path_display,
                )
            if isinstance(unknown, list):
                return None
        message = "ack: error: invalid result"
        return _addressed(f"<clive>{message}</clive>", call_id, path_display)
    result = _visible_tool_result(name, output_text, arguments)
    return _addressed(result, call_id, path_display)


def _read_only_fs(arguments):
    operations = arguments.get("ops")
    if not isinstance(operations, list) or not operations:
        return False
    for operation in operations:
        if not isinstance(operation, dict):
            return False
        if operation.get("op") not in ("read", "glob"):
            return False
    return True


def _call_arguments(arguments):
    """The call's argument object, or {} when it is missing or malformed."""
    try:
        values = json.loads(arguments or "{}")
    except ValueError, RecursionError:
        return {}
    return values if isinstance(values, dict) else {}


def _visible_tool_result(name, output_text, arguments):
    value = _json_object(output_text)
    if value is None or "status" not in value:
        if name == "ps" and value is not None and _ps_output(value) is not None:
            return tool_call_message(name, output_text)
        try:
            structured = json.loads(output_text)
        except ValueError, RecursionError:
            if output_text.lstrip().startswith(("{", "[")):
                structured = None
            else:
                text = safe_display_text(output_text)
                if text == output_text.strip():
                    text = output_text
                return tool_call_message(name, text)
        text = _structured_result_text(name, structured)
        return f"<clive>{escape(legal_xml_text(text))}</clive>"
    status = value.get("status")
    if (
        name == "paste"
        and status == "ok"
        and value.get(OUTPUT_DISPLAY_FIELD) != OUTPUT_DISPLAY_REFERENCE
    ):
        return "<clive>paste: error: invalid reference result</clive>"
    # A command's exit code describes its result; it never decides whether its
    # output is useful. Failed checks and malformed invocations need their raw
    # output most, so every recorded artifact remains visible for every status.
    if name in {"run", "json_query", "ripgrep", "read_command_output"} or (
        name == "paste"
        and value.get(OUTPUT_DISPLAY_FIELD) == OUTPUT_DISPLAY_REFERENCE
    ):
        command_output = _command_result_reference(value)
    else:
        command_output = None
    matches = _ripgrep_output(value) if name == RIPGREP_TOOL_NAME else None
    # A successful call's artifact outranks its matches; a failure shows the
    # matches that explain it.
    if matches and (status != "ok" or command_output is None):
        command_output = escape(legal_xml_text(matches))
    if status == "ok":
        if command_output is None:
            return None
        return f"<clive>{command_output}</clive>"
    if not isinstance(status, str) or status not in {
        "failed",
        "error",
        "timeout",
        "interrupted",
    }:
        text = _structured_result_text(name, value)
        return f"<clive>{escape(legal_xml_text(text))}</clive>"
    key = safe_display_text(_call_arguments(arguments).get("key", name), name)
    label = "error" if status in {"failed", "error"} else status
    reason = value.get("reason") or value.get("stderr") or value.get("error")
    suffix = f": {safe_display_text(reason)}" if reason else ""
    text = legal_xml_text(f"{key}: {label}{suffix}")
    status_line = f'<span color="#E06C75">{escape(text)}</span>'
    if command_output is not None:
        status_line = f"{command_output}\n{status_line}"
    return f"<clive>{status_line}</clive>"


def _structured_result_text(name, value):
    name = safe_display_text(name, "tool")
    if isinstance(value, dict):
        error = value.get("error") or value.get("reason")
        if error:
            return f"{name}: error: {safe_display_text(error)}"
        rejected = value.get("rejected_tool_result")
        if isinstance(rejected, dict):
            exceeded = rejected.get("exceeded")
            dimensions = ""
            if isinstance(exceeded, list):
                dimensions = ", ".join(
                    safe_display_text(item)
                    for item in exceeded
                    if isinstance(item, str)
                )
            detail = f" ({dimensions})" if dimensions else ""
            path = rejected.get("output_file")
            if path:
                reference = f"; full output: {safe_display_text(path)}"
            else:
                reference = ""
            return f"{name}: result exceeded expectations{detail}{reference}"
        results = value.get("results")
        if isinstance(results, list):
            failures = []
            for result in results:
                if not isinstance(result, dict):
                    continue
                reason = result.get("error") or result.get("reason")
                if reason:
                    key = safe_display_text(result.get("key"), name)
                    failures.append(
                        f"{key}: error: {safe_display_text(reason)}"
                    )
            if failures:
                return "\n".join(failures)
        servers = value.get("servers")
        if isinstance(servers, list):
            lines = [
                f"{safe_display_text(server.get('name'))}: "
                f"{safe_display_text(server.get('status'))}"
                for server in servers
                if isinstance(server, dict)
            ]
            return "\n".join(lines) if lines else "No MCP servers."
    return f"{name}: result available in session history"


def tool_presentation_journal_message(complete, visible):
    """Retain full details, and replay only the live presentation."""
    if complete is None:
        if visible:
            return mark_local_presentation(visible)
        return '<clive display="false"></clive>'
    if visible == complete:
        return mark_local_presentation(complete)
    hidden = "".join(
        _hidden_fragment(fragment) for fragment in _journal_fragments(complete)
    )
    if visible is None:
        return hidden
    return f"{hidden}\n{mark_local_presentation(visible)}"


def mark_local_presentation(fragment):
    """Mark locally produced display content without changing its text."""
    attribute = f' {PRESENTATION_ATTRIBUTE}="{LOCAL_PRESENTATION_VALUE}"'

    def mark(match):
        opening = match.group()
        if re.search(r"\sdisplay=[\"']false[\"']", opening) or re.search(
            rf"\s{PRESENTATION_ATTRIBUTE}=[\"']{LOCAL_PRESENTATION_VALUE}[\"']",
            opening,
        ):
            return opening
        return opening.replace("<clive", f"<clive{attribute}", 1)

    return re.sub(r"<clive(?=[\s>])[^>]*>", mark, fragment)


def _hidden_fragment(fragment):
    """Mark a fragment audit-only.

    The marker goes first so a replay still recognizes it by prefix
    however many other attributes the fragment carries.
    """
    if not fragment.startswith("<clive"):
        return fragment
    marker = len("<clive")
    return f'{fragment[:marker]} display="false"{fragment[marker:]}'


def _tool_output_details(result):
    command_output = _command_result_reference(result)
    if command_output is not None:
        return command_output
    for field in ("output", "content", "diff", "reason"):
        payload = result.get(field)
        if isinstance(payload, str) and payload:
            return escape(legal_xml_text(payload))
    return ""


def _command_result_reference(result):
    if result.get(OUTPUT_DISPLAY_FIELD) == OUTPUT_DISPLAY_REFERENCE:
        return output_file_references(result) or None
    paths = [result.get("raw_output_path"), result.get("output_path")]
    references = [
        command_output_reference(path)
        for path in paths
        if isinstance(path, str)
    ]
    if not references:
        return None
    return "".join(references)


def usage_meta_message(usage):
    input_tokens = usage["input_tokens"]
    output_tokens = usage["output_tokens"]
    details = usage["input_tokens_details"]
    cached_tokens = details["cached_tokens"]
    cache_write_tokens = details.get("cache_write_tokens", 0)
    cache_rate = 100 * cached_tokens / input_tokens if input_tokens else 0
    text = (
        f"input {input_tokens}; cached {cached_tokens} ({cache_rate:.1f}%); "
        f"cache write {cache_write_tokens}; output {output_tokens}"
    )
    return mark_local_presentation(
        '<clive meta="true"><span color="#FF69B4">'
        f"{escape(text)}</span></clive>"
    )


def render_jsonl_records(records, pygments_style):
    for record in records:
        item = json.loads(record)
        for content in item.get("content", ()):
            text = content.get("text")
            if not isinstance(text, str):
                continue
            if (
                item.get("role") == "assistant"
                and content.get("type") == "output_text"
            ):
                body = escape(legal_xml_text(text))
                fragment = f"<response>{body}</response>"
                display_xml(fragment, color=True, pygments_style=pygments_style)
            elif text.lstrip().startswith(("<clive", "<developer", "<user")):
                fragment = text.lstrip()
                if _hidden_journal_fragment(fragment):
                    continue
                with XmlTerminalFilter(
                    color=True,
                    pygments_style=pygments_style,
                    summarize_untrusted_legacy=True,
                ) as terminal_filter:
                    terminal_filter.feed(fragment)


def tail_meta_log(meta_path, poll_seconds, pygments_style):
    if meta_path.suffix == ".jsonl":
        _tail_jsonl(meta_path, poll_seconds, pygments_style)
        return
    _tail_transcript(meta_path, poll_seconds, pygments_style)


def replay_transcript(
    meta_path, color, pygments_style, stream, tool_resolver=None
):
    """Render one complete journal through the current display code."""
    remaining = meta_path.stat().st_size
    with meta_path.open("rb") as meta_log:
        document = meta_log.read(remaining).decode("utf-8", errors="replace")
    fragments = list(_journal_fragments(document))
    superseded = _superseded_fragments(fragments)
    for fragment in fragments:
        displayed = _replayed_fragment(fragment, superseded)
        if displayed is None:
            continue
        with XmlTerminalFilter(
            color=color,
            pygments_style=pygments_style,
            base_directory=meta_path.parent,
            stream=stream,
            tool_resolver=tool_resolver,
            summarize_untrusted_legacy=True,
            trust_local_presentations=True,
        ) as terminal_filter:
            terminal_filter.feed(displayed)


def _superseded_fragments(fragments):
    """What replaces each superseded result, by call id.

    A later record wins, so summarizing one result twice displays the
    newest replacement rather than the first.
    """
    replacements = {}
    for fragment in fragments:
        match = _SUPERSEDE_ROOT.match(fragment)
        if match is None:
            continue
        body = fragment[match.end() :]
        end = body.rfind("</supersede>")
        if end >= 0:
            body = body[:end]
        replacements[_attribute_value(match)] = body
    return replacements


def _replayed_fragment(fragment, superseded):
    """What a replay displays for one fragment, or nothing at all."""
    if _SUPERSEDE_ROOT.match(fragment) is not None:
        # The record is drawn where the result it names was written.
        return None
    if _hidden_journal_fragment(fragment):
        return None
    match = _FRAGMENT_CALL_ID.match(fragment)
    if match is None:
        return fragment
    return superseded.get(_attribute_value(match), fragment)


def _attribute_value(match):
    double_quoted, single_quoted = match.groups()
    text = single_quoted if double_quoted is None else double_quoted
    return unescape(text, _ATTRIBUTE_ENTITIES)


def _hidden_journal_fragment(fragment):
    return fragment.startswith((
        # The marker may be followed by another attribute, so the
        # element cannot be required to end here.
        '<clive display="false"',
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
        if end >= 0 and name not in {"command-output", "supersede"}:
            for following in _JOURNAL_ROOT.finditer(document, match.end(), end):
                if following.group(1) != "command-output":
                    yield document[match.start() : following.start()]
                    offset = following.start()
                    break
            else:
                following = None
            if following is not None:
                continue
        if end < 0:
            following = _JOURNAL_ROOT.search(document, match.end())
            if following is None:
                yield document[match.start() :]
                return
            end = following.start()
        else:
            end += len(marker)
            # The journal separator is not element content. In particular,
            # an invisible entry must not display its separator as a row.
            yield document[match.start() : end]
            if document[end : end + 1] == "\n":
                end += 1
            offset = end
            continue
        yield document[match.start() : end]
        offset = end


def _tail_transcript(meta_path, poll_seconds, pygments_style):
    with XmlTerminalFilter(
        color=True,
        pygments_style=pygments_style,
        base_directory=meta_path.parent,
        summarize_untrusted_legacy=True,
        trust_local_presentations=True,
    ) as terminal_filter:
        with meta_path.open(encoding="utf-8") as meta_log:
            while True:
                chunk = meta_log.read(DEFAULT_BUFFER_SIZE)
                if not chunk:
                    time.sleep(poll_seconds)
                    continue
                terminal_filter.feed(chunk)


def _tail_jsonl(meta_path, poll_seconds, pygments_style):
    pending = ""
    with meta_path.open(encoding="utf-8") as meta_log:
        while True:
            chunk = meta_log.read()
            if not chunk:
                time.sleep(poll_seconds)
                continue
            pending += chunk
            while "\n" in pending:
                record, pending = pending.split("\n", maxsplit=1)
                render_jsonl_records((record,), pygments_style)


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


def command_output_message(command, output_path, truncated):
    path = str(output_path)
    note = "Full command output" if truncated else "Command output"
    return (
        f"<clive>User shell command: `{escape(command)}`\n"
        f"{note} written to "
        f'<ref type="file" path={quoteattr(path)}>{escape(path)}</ref>'
        "</clive>"
    )


def command_output_reference(
    output_path, displayed_bytes=None, max_output_bytes=None
):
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
    if displayed_bytes is None or max_output_bytes is None:
        return f"<command-output path={quoteattr(name)}/>"
    return (
        f"<command-output path={quoteattr(name)} "
        f'max-bytes="{max_output_bytes}" bytes="{displayed_bytes}"/>'
    )


def _displayed_bytes(attributes):
    value = attributes.get("bytes")
    try:
        limit = int(value)
    except TypeError, ValueError:
        return None
    return None if limit < 0 else limit


def startup_files_message(
    startup_files, tools, working_directory, provider, model
):
    if not startup_files:
        return None
    lines = [f"Working directory: {working_directory}", "Startup files read:"]
    instruction_files = []
    for item in startup_files:
        suffix = ""
        if "instruction_error" in item:
            lines.append(_discovery_failure(item))
            continue
        if item["instructions"]:
            suffix = f" (included in model instructions, {item['digest']})"
        elif "model_report_instructions" in item:
            suffix = f" (included in this model report, {item['digest']})"
            instruction_files.append(item)
        lines.append(f"{item['path']}{suffix}")
    if tools:
        names = " ".join(sorted(tool["name"] for tool in tools))
        schema = json.dumps(tools, sort_keys=True, separators=(",", ":"))
        digest = content_digest(schema.encode("utf-8"))
        lines.append(f"Tools offered: {names} ({digest})")
        lines.append(
            f"Context Triage: {provider}/{model} classifies results "
            f"over {RETENTION_DECISION_MIN_TOKENS} tokens"
        )
    audit = escape(legal_xml_text("\n".join(lines)))
    if not instruction_files:
        return f'<clive display="false">{audit}</clive>'
    # Paths, digests and tool names are literal text, where a markdown
    # marker such as an underscore in a tool name means nothing, so only
    # the instruction file is styled as markdown. It nests in a span
    # rather than another clive element because a journal fragment ends
    # at the first closing tag of the element that opened it.
    reports = [audit]
    for item in instruction_files:
        path = escape(legal_xml_text(item["path"]))
        reports.append(f"Instructions from {path}:")
        if item.get("explicit"):
            reports.append("Applies to: explicit configuration, whole session")
        elif "scopes" in item:
            scopes = ", ".join(item["scopes"])
            reports.append(f"Applies to: {escape(legal_xml_text(scopes))}")
        if "source_digest" in item:
            reports.append(f"Source bytes: {item['source_digest']}")
        instructions = escape(legal_xml_text(item["model_report_instructions"]))
        reports.append(f'<span markdown="true">{instructions}</span>')
    report = "\n".join(reports)
    return f'<clive display="false">{report}</clive>'


def startup_files_display_message(startup_files):
    if not startup_files:
        return None
    home = Path.home()
    lines = []
    for item in startup_files:
        if "instruction_error" in item:
            lines.append(_discovery_failure(item))
            continue
        path = _home_relative_path(item["path"], home)
        via = item.get("symlink_via")
        link = f" [symlink via {_home_relative_path(via, home)}]" if via else ""
        purpose = _startup_file_purpose(item, home)
        count = item.get("token_count")
        tokens = f" ({count} tok)" if count is not None else ""
        lines.append(f"Reading {path}{link}{tokens} ({purpose})")
    body = escape(legal_xml_text("\n".join(lines)))
    return f"<clive>{body}</clive>"


def _discovery_failure(item):
    return f"Instruction discovery failed: {item['instruction_error']}"


def format_skills(skills, *, color, width=None, verbose=False):
    if not skills:
        return "No skills available."
    width = _terminal_width() if width is None else width
    if not verbose:
        return _compact_skills(skills, color=color, width=width)
    home = Path.home()
    entries = [style("Skills", HEADING_STYLE, color)]
    for name, skill in sorted(skills.items()):
        description = textwrap.fill(
            skill.description or "No description",
            width=width,
            initial_indent="  ",
            subsequent_indent="  ",
        )
        path = _home_relative_path(skill.path, home)
        entries.append(
            f"{style(name, f'1;{CYAN}', color)} "
            f"{style(f'[{skill.source}]', REASONING_STYLE, color)}\n"
            f"{style(description, LIGHT_GREY, color)}\n"
            f"{style(f'  {path}', REASONING_STYLE, color)}"
        )
    return "\n\n".join(entries)


def _compact_skills(skills, *, color, width):
    name_width = min(max(map(len, skills)), max(1, width // 3))
    source_width = min(
        max(len(skill.source) for skill in skills.values()), max(1, width // 4)
    )
    description_width = max(1, width - name_width - source_width - 4)
    heading = "Skills (use /skills -v for full details)"
    lines = [style(heading, HEADING_STYLE, color)]
    for name, skill in sorted(skills.items()):
        name = _skill_label(name, name_width).ljust(name_width)
        source = _skill_label(skill.source, source_width).ljust(source_width)
        definition = (skill.description or "No description").partition(". ")[0]
        definition = textwrap.shorten(
            definition, width=description_width, placeholder="…"
        )
        lines.append(
            f"{style(name, f'1;{CYAN}', color)}  "
            f"{style(source, REASONING_STYLE, color)}  "
            f"{style(definition, LIGHT_GREY, color)}"
        )
    return "\n".join(lines)


def _skill_label(text, width):
    return text if len(text) <= width else f"{text[: width - 1]}…"


def _home_relative_path(path, home):
    path = Path(path)
    if path == home:
        return "~"
    if path.is_relative_to(home):
        return f"~/{path.relative_to(home)}"
    return str(path)


def _startup_file_purpose(item, home):
    layer = item.get("configuration_layer")
    if layer is not None:
        if layer == "default":
            return "default configuration"
        return f"{layer} configuration overrides"
    if item["instructions"]:
        return "system prompt"
    if "model_report_instructions" not in item:
        return "configuration"
    if item.get("explicit") or "scopes" not in item:
        return "additional instructions; whole session"
    if item.get("compatibility"):
        kind = "compatibility instructions"
    else:
        kind = "instructions"
    scopes = ", ".join(
        _home_relative_path(scope, home) for scope in item["scopes"]
    )
    return f"{kind}; scope: {scopes}"


def print_header(
    auth,
    session_directory,
    provider,
    model,
    reasoning_effort,
    color,
    release="0.1.0",
    *,
    user_config_path=None,
    output=None,
):
    if output is None:
        output = sys.stdout
    title = style("CLIVE", f"1;{CYAN}", color)
    separator = style("/", LIGHT_GREY, color)
    release = style(release, LIGHT_GREY, color)
    print(f"{title} {separator} {release}", file=output)
    model_name = (
        f"{style(provider, CYAN, color)} {separator} "
        f"{style(model, GREEN, color)}"
    )
    rows = [("model", model_name)]
    if reasoning_effort is not None:
        rows.append(("effort", style(reasoning_effort, GREEN, color)))
    auth_status = "signed in" if auth.is_authenticated else "signed out"
    auth_color = GREEN if auth.is_authenticated else LIGHT_GREY
    rows.append(("auth", style(auth_status, auth_color, color)))
    rows.append(("session", style(str(session_directory), CYAN, color)))
    if user_config_path is not None:
        rows.append(("user config", style(str(user_config_path), CYAN, color)))
    for label, value in rows:
        label_text = style(f"  {label:<8} ", LIGHT_GREY, color)
        print(f"{label_text}{value}", file=output)


def style(text, code, color):
    if not color:
        return text
    return f"\x1b[{code}m{text}\x1b[0m"


def prompt(color):
    if not color:
        return ""
    return f"\x01\x1b[{INPUT_BACKGROUND}m\x02"
