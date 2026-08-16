"""Streaming model and session-log rendering for terminal display.

The model streams raw Markdown in response text; the conversation and
session logs keep it verbatim. This module styles a small construct set
with ANSI escapes as text arrives: ATX headings, **bold**, *italic*,
`inline code`, and ``` fenced code blocks. Every other construct passes
through unchanged. Emphasis and code spans resolve within one line and a
fence within one block, so a chunk boundary can only delay output, never
change what is displayed.
"""

import json
import os
import sys
import time
from xml.parsers import expat
from xml.sax.saxutils import escape
from xml.sax.saxutils import quoteattr

from clive.session.history import append_prefix
from clive.terminal.diff import render_unified_diff
from clive.terminal.table import StreamingTable

CYAN = "38;2;86;182;194"
GREEN = "38;2;120;200;140"
LIGHT_GREY = "38;2;160;160;160"
YELLOW = "38;2;220;180;80"
INPUT_BACKGROUND = "48;2;24;24;24"

HEADING_STYLE = "1;38;2;220;220;220"
CODE_STYLE = "38;2;209;154;102"

# Give up waiting for a closing marker past this many characters and
# emit the text literally, so a stray marker cannot stall streaming.
INLINE_LIMIT = 200


class _XmlTerminalFilter:
    def __init__(self, color):
        self._color = color
        self._styles = [None]
        self._elements = []
        self._markdown = MarkdownStyler()
        self._last_character = None
        self._wrote_colored_text = False
        self._table = None
        self._rendered_table = ""
        self._diff = None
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
        elif name == "clive":
            style_code = YELLOW
        elif name == "span":
            span_style = _truecolor(attributes.get("color"))
            if span_style is not None:
                style_code = span_style
        elif name == "ref":
            style_code = f"4;{CYAN}"
        elif name == "table":
            try:
                terminal_width = os.get_terminal_size().columns
            except OSError:
                terminal_width = 80
            self._table = StreamingTable(max_width=terminal_width)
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
                    if _can_replace_output():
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
        self._styles.pop()

    def _write_text(self, text):
        if self._diff is not None:
            self._diff.append(text)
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
            styled = self._markdown.feed(text, self._styles[-1])
            if styled:
                self._write_raw(styled)
                self._wrote_colored_text = True
            return
        self._write_styled(text)

    def _markdown_active(self):
        return "response" in self._elements and self._elements[-1] in (
            "response",
            "span",
        )

    def _flush_markdown(self):
        styled = self._markdown.flush(self._styles[-1])
        if styled:
            self._write_raw(styled)
            self._wrote_colored_text = True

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
        replacement = getattr(sys.stdout, "replace_output", None)
        if callable(replacement):
            if not self._rendered_table:
                style_code = self._styles[-1]
                prefix = (
                    "\x1b[0m" if style_code is None else f"\x1b[{style_code}m"
                )
                print(prefix, end="", flush=True)
                self._wrote_colored_text = True
            replacement(self._rendered_table, rendered)
        self._rendered_table = rendered
        self._last_character = rendered[-1]

    def _write_diff(self, document):
        try:
            terminal_width = os.get_terminal_size().columns
        except OSError:
            terminal_width = 80
        rendered = render_unified_diff(document, max_width=terminal_width)
        self._write_raw(rendered, last_character=rendered[-1])
        self._wrote_colored_text = True

    def _write_raw(self, text, *, last_character=None):
        if not text:
            return
        print(text, end="", flush=True)
        self._last_character = last_character or text[-1]

    def _finish_output(self):
        if self._color and self._wrote_colored_text:
            print("\x1b[0m", end="", flush=True)
        if self._last_character not in (None, "\n"):
            print()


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


def _can_replace_output():
    return callable(getattr(sys.stdout, "replace_output", None))


def display_xml(fragment, color):
    with _XmlTerminalFilter(color) as terminal_filter:
        terminal_filter.feed(fragment)


def stream_response(response, prefix_log, color):
    wrote_text = False
    with _XmlTerminalFilter(color) as terminal_filter:
        while True:
            try:
                delta = next(response)
            except StopIteration as completed:
                if wrote_text:
                    append_prefix(prefix_log, "\n")
                return completed.value
            wrote_text = True
            append_prefix(prefix_log, delta)
            terminal_filter.feed(delta)


def tool_call_message(name, output_text):
    results = _tool_results(output_text)
    diff_fragment = _tool_diff_fragment(results)
    if diff_fragment is not None:
        return diff_fragment
    summary = _summarize_tool_output(results, output_text)
    text = f"{name}: {summary}"
    details = _tool_output_details(results)
    if details:
        text = f"{text}\n{details}"
    return f"<clive>{escape(legal_xml_text(text))}</clive>"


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
        for file in result.get("files", ()):
            if file.get("status") not in {"failed", "conflict"}:
                continue
            reason = file.get("reason", file["status"])
            details.append(f"{file['path']}: {reason}")
        if result.get("diff"):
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
            details.append(f"{result['key']} {result['status']}\n{payload}")
    suffix = ""
    if details:
        suffix = "\n" + escape(legal_xml_text("\n".join(details)))
    escaped_diff = escape(legal_xml_text(document))
    return f"<clive><diff>{escaped_diff}</diff>{suffix}</clive>"


def _tool_output_details(results):
    if results is None:
        return ""
    details = []
    labels_results = len(results) > 1
    for result in results:
        payload = next(
            (
                result[field]
                for field in ("output", "content", "diff", "reason")
                if isinstance(result.get(field), str) and result[field]
            ),
            None,
        )
        if payload is None:
            continue
        if labels_results:
            details.append(f"[{result['key']}]\n{payload}")
        else:
            details.append(payload)
    return "\n".join(details)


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


def render_meta_fragments(fragments):
    for fragment in fragments:
        display_xml(fragment, color=True)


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
    pending = ""
    is_jsonl = meta_path.suffix == ".jsonl"
    with meta_path.open(encoding="utf-8") as meta_log:
        while True:
            chunk = meta_log.read()
            if not chunk:
                time.sleep(0.1)
                continue
            pending += chunk
            while "\n" in pending:
                fragment, pending = pending.split("\n", maxsplit=1)
                if is_jsonl:
                    render_jsonl_records((fragment,))
                else:
                    render_meta_fragments((f"{fragment}\n",))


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


def command_output_message(output_path):
    path = str(output_path)
    return (
        "<clive>Command output written to "
        f'<ref type="file" path={quoteattr(path)}>{escape(path)}</ref>'
        "</clive>"
    )


def startup_files_message(startup_files):
    if not startup_files:
        return None
    lines = ["Startup files read:"]
    for item in startup_files:
        suffix = (
            " (included in model instructions)" if item["instructions"] else ""
        )
        lines.append(f"{item['path']}{suffix}")
    text = legal_xml_text("\n".join(lines))
    return f"<clive>{escape(text)}</clive>"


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
    auth_color = GREEN if auth.is_authenticated else YELLOW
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
