import io
import json
import os
import re
from contextlib import redirect_stdout

import pytest

from clive.session.rendering import _XmlTerminalFilter
from clive.session.rendering import display_xml
from clive.session.rendering import MarkdownStyler
from clive.session.rendering import print_header
from clive.session.rendering import render_jsonl_records
from clive.session.rendering import render_meta_fragments
from clive.session.rendering import tool_call_message
from clive.session.rendering import usage_meta_message

GREY = "38;2;160;160;160"
CYAN = "38;2;86;182;194"
GREEN = "38;2;120;200;140"
QUOTE = "38;2;120;120;120"


def strip_ansi(text):
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def render(chunks, style=GREY, width=80):
    styler = MarkdownStyler(width)
    output = "".join(styler.feed(chunk, style) for chunk in chunks)
    return output + styler.flush(style)


def test_plain_text_streams_immediately():
    styler = MarkdownStyler()
    assert strip_ansi(styler.feed("partial sentence", GREY)) == (
        "partial sentence"
    )


def test_bold_split_across_chunks():
    output = render(["some **bo", "ld** text"])
    assert strip_ansi(output) == "some bold text"
    assert f"\x1b[0;1;{GREY}mbold" in output


def test_italic_and_inline_code():
    output = render(["run *now* via `make check` please"])
    assert strip_ansi(output) == "run now via make check please"
    assert f"\x1b[0;3;{GREY}mnow" in output
    assert "\x1b[0;38;2;209;154;102mmake check" in output


def test_heading_marker_is_dropped_and_styled():
    output = render(["## Results\nbody\n"])
    assert strip_ansi(output) == "Results\nbody\n"
    assert "\x1b[0;1;38;2;220;220;220mResults\n" in output


def test_fence_markers_dropped_and_content_styled():
    output = render(["before\n```python\nx = 1\n", "```\nafter\n"])
    assert strip_ansi(output) == "before\nx = 1\nafter\n"
    assert "\x1b[0;38;2;209;154;102mx = 1\n" in output


@pytest.mark.parametrize("text", ["- item\n", "* item\n", "+ item\n"])
def test_list_markers_normalize_to_one_styled_bullet(text):
    output = render([text])
    assert strip_ansi(output) == "- item\n"
    assert f"\x1b[0;{CYAN}m-" in output


def test_nested_list_indent_is_preserved():
    output = render(["- outer\n    - inner\n"])
    assert strip_ansi(output) == "- outer\n    - inner\n"


def test_task_boxes_replace_the_bullet_and_mark_completion():
    output = render(["- [x] done\n- [ ] todo\n"])
    assert strip_ansi(output) == "[x] done\n[ ] todo\n"
    assert f"\x1b[0;{GREEN}m[x]" in output
    assert f"\x1b[0;{GREY}m[ ]" in output


def test_ordered_list_keeps_its_number():
    output = render(["1. first\n27) later\n"])
    assert strip_ansi(output) == "1. first\n27. later\n"
    assert f"\x1b[0;{CYAN}m1." in output


def test_blockquote_bar_colors_the_rest_of_its_line():
    output = render(["> quoted **word**\nplain\n"])
    assert strip_ansi(output) == "| quoted word\nplain\n"
    assert f"\x1b[0;{QUOTE}m| " in output
    assert f"\x1b[0;{QUOTE}mquoted " in output
    assert f"\x1b[0;{GREY}mplain\n" in output


def test_horizontal_rule_fills_the_terminal_width():
    output = render(["a\n---\nb\n"], width=12)
    assert strip_ansi(output) == "a\n" + "-" * 12 + "\nb\n"


def test_strikethrough_and_link_render_without_markers():
    output = render(["~~gone~~ see [docs](http://x/y)\n"])
    assert strip_ansi(output) == "gone see docs\n"
    assert f"\x1b[0;9;{GREY}mgone" in output
    assert f"\x1b[0;4;{CYAN}mdocs" in output


@pytest.mark.parametrize(
    "text",
    [
        "2 * 3 = 6\n",
        "a ** b\n",
        "ls *.py\n",
        "#!/usr/bin/env zsh\n",
        "#nospace\n",
        "`` \n",
        "2026 was a year\n",
        "-x marks it\n",
        "-- two dashes\n",
        "~single~\n",
        "[not a link]\n",
    ],
)
def test_non_markdown_marker_uses_pass_through_unstyled(text):
    output = render([text])
    assert strip_ansi(output) == text
    plain_prefix = f"\x1b[0;{GREY}m"
    styles = set(re.findall(r"\x1b\[[0-9;]*m", output))
    assert styles == {plain_prefix}


MARKDOWN_SAMPLE = """# Plan
Some **bold** and *it* and `code` and ~~gone~~ and [docs](http://x).

- alpha
- [x] done
- [ ] todo
    - nested
1. first
2) second

> quoted **word** line
---
```python
x = 1
```
2026 was a year, ls *.py, 2 * 3 = 6, -x, [not a link], ~one~
"""


def styled_characters(text):
    """Pair every visible character with the style in force for it."""
    pairs = []
    style = None
    index = 0
    while index < len(text):
        match = re.compile(r"\x1b\[([0-9;]*)m").match(text, index)
        if match:
            style = match.group(1)
            index = match.end()
            continue
        pairs.append((style, text[index]))
        index += 1
    return pairs


@pytest.mark.parametrize("size", [1, 2, 3, 5, 7, 13, 64])
def test_chunk_boundaries_never_change_what_is_displayed(size):
    document = MARKDOWN_SAMPLE
    chunks = [document[i : i + size] for i in range(0, len(document), size)]

    assert styled_characters(render(chunks)) == styled_characters(
        render([document])
    )


def test_unclosed_marker_resolves_literally_at_flush():
    output = render(["tail is **open"])
    assert strip_ansi(output) == "tail is **open"


def test_unclosed_marker_resolves_literally_at_newline():
    output = render(["no closer `here\nnext line\n"])
    assert strip_ansi(output) == "no closer `here\nnext line\n"


def test_marker_left_open_past_limit_streams_literally():
    styler = MarkdownStyler()
    head = styler.feed("**" + "x" * 300, GREY)
    assert "x" * 300 in strip_ansi(head + styler.flush(GREY))


def test_fenced_block_streams_flat_then_offers_a_highlight():
    styler = MarkdownStyler(80)
    streamed = styler.feed("```python\ndef f(x):\n", GREY)

    assert styler.take_highlight() is None
    assert strip_ansi(streamed) == "def f(x):\n"

    streamed += styler.feed("    return x * 2\n```\n", GREY)
    highlighted = styler.take_highlight()

    assert strip_ansi(streamed) == "def f(x):\n    return x * 2\n"
    assert highlighted is not None
    source, rendered, _ = highlighted
    assert source == "def f(x):\n    return x * 2\n"
    assert strip_ansi(rendered) == source
    assert "\x1b[38;2;198;120;221mdef" in rendered


@pytest.mark.parametrize(
    "document",
    [
        "```\nplain text\n```\n",
        "```notalanguage\nx = 1\n```\n",
        "```python\nx = 1\n",
    ],
)
def test_no_highlight_without_a_closed_block_in_a_known_language(document):
    styler = MarkdownStyler(80)
    styler.feed(document, GREY)
    styler.flush(GREY)

    assert styler.take_highlight() is None


def test_highlight_is_dropped_when_text_follows_the_block():
    styler = MarkdownStyler(80)
    styler.feed("```python\nx = 1\n```\nafter\n", GREY)

    assert styler.take_highlight() is None


def test_finished_code_block_repaints_over_the_streamed_text(monkeypatch):
    monkeypatch.setattr(
        os, "get_terminal_size", lambda *_: os.terminal_size((80, 24))
    )
    replacements = []

    class Replaceable(io.StringIO):
        def replace_output(self, previous, current):
            replacements.append((previous, current))

    output = Replaceable()
    with redirect_stdout(output), _XmlTerminalFilter(color=True) as rendering:
        rendering.feed("<response>```python\nx = 1\n")
        rendering.feed("```\n</response>")

    assert len(replacements) == 1
    previous, current = replacements[0]
    assert previous == "x = 1\n"
    assert strip_ansi(current) == "x = 1\n"
    assert current != previous


def test_code_block_taller_than_the_screen_is_not_repainted(monkeypatch):
    monkeypatch.setattr(
        os, "get_terminal_size", lambda *_: os.terminal_size((80, 4))
    )
    replacements = []

    class Replaceable(io.StringIO):
        def replace_output(self, previous, current):
            replacements.append((previous, current))

    body = "".join(f"x = {n}\n" for n in range(10))
    output = Replaceable()
    with redirect_stdout(output), _XmlTerminalFilter(color=True) as rendering:
        rendering.feed(f"<response>```python\n{body}```\n</response>")

    assert replacements == []
    assert strip_ansi(output.getvalue()).count("x = ") == 10


def test_unclosed_fence_styles_rest_as_code():
    output = render(["```\ncode line\n", "more\n"])
    assert strip_ansi(output) == "code line\nmore\n"
    assert "\x1b[0;38;2;209;154;102mcode line\n" in output


def test_none_base_style_resets_instead_of_coloring():
    output = render(["plain **bold**"], style=None)
    assert strip_ansi(output) == "plain bold"
    assert "\x1b[0mplain " in output
    assert "\x1b[0;1mbold" in output


def test_tool_output_formats_payloads_and_escapes_xml():
    output = json.dumps({
        "results": [{"key": "list", "status": "ok", "output": "<two> & three"}]
    })

    assert tool_call_message("fs", output) == (
        "<clive>fs: list ok\n&lt;two&gt; &amp; three</clive>"
    )


def test_tool_output_prefers_semantic_diff():
    output = json.dumps({
        "results": [
            {"key": "patch", "status": "applied", "diff": "--- a\n+++ b\n"}
        ]
    })

    assert tool_call_message("fs", output) == (
        "<clive><diff>--- a\n+++ b\n</diff></clive>"
    )


def test_malformed_xml_degrades_to_raw_output():
    output = io.StringIO()
    with redirect_stdout(output):
        with _XmlTerminalFilter(color=True) as terminal_filter:
            terminal_filter.feed("<response>ok ")
            terminal_filter.feed("& broken</wrong>")
            terminal_filter.feed(" tail")

    plain = strip_ansi(output.getvalue())
    assert "ok " in plain
    assert "& broken</wrong>" in plain
    assert " tail" in plain


def test_no_color_passes_malformed_xml_through(capsys):
    display_xml("plain & <broken", color=False)

    assert "plain & <broken" in capsys.readouterr().out


def test_invalid_table_degrades_without_losing_text(capsys):
    with _XmlTerminalFilter(color=True) as terminal_filter:
        terminal_filter.feed(
            "<response><table>\nnot json\n</table>after</response>"
        )

    plain = strip_ansi(capsys.readouterr().out)
    assert "not json" in plain
    assert "after" in plain


def test_usage_message_reports_cache_rate():
    usage = {
        "input_tokens": 2600,
        "output_tokens": 180,
        "input_tokens_details": {
            "cached_tokens": 2000,
            "cache_write_tokens": 400,
        },
    }

    assert "cached 2000 (76.9%)" in usage_meta_message(usage)


def test_jsonl_records_render_xml_text(capsys):
    fragment = '<clive><span color="#FF69B4">cache hit</span></clive>'
    record = json.dumps({
        "role": "developer",
        "content": [{"type": "input_text", "text": fragment}],
    })

    render_jsonl_records((record,))

    output = capsys.readouterr().out
    assert "cache hit" in output
    assert "<clive" not in output


def test_tool_output_labels_multiple_payloads():
    output = json.dumps({
        "results": [
            {"key": "first", "status": "ok", "content": "alpha"},
            {"key": "second", "status": "failed", "reason": "bad"},
        ]
    })
    assert "[first]\nalpha\n[second]\nbad" in tool_call_message("fs", output)


def test_partial_diff_keeps_file_failure():
    output = json.dumps({
        "results": [
            {
                "key": "patch",
                "status": "partial",
                "diff": "--- a\n+++ a\n",
                "files": [
                    {
                        "path": "missing.py",
                        "status": "failed",
                        "reason": "file is missing",
                    }
                ],
            }
        ]
    })
    assert "missing.py: file is missing" in tool_call_message("fs", output)


def test_diff_element_renders_summary_and_line_numbers(capsys):
    display_xml(
        "<clive><diff>--- file.py\n+++ file.py\n"
        "@@ -1 +1 @@\n-before\n+after\n</diff></clive>",
        color=True,
    )
    plain = strip_ansi(capsys.readouterr().out)
    assert "Patched file.py  +1 -1" in plain
    assert "- before" in plain
    assert "+ after" in plain


def test_invalid_span_color_inherits_parent_style(capsys):
    display_xml(
        '<response><span color="nope">first</span>'
        "<span>second</span></response>",
        color=True,
    )
    assert "firstsecond" in strip_ansi(capsys.readouterr().out)


def test_markdown_pending_text_survives_xml_degradation(capsys):
    with _XmlTerminalFilter(color=True) as terminal_filter:
        terminal_filter.feed("<response>keep **this")
        terminal_filter.feed("</wrong>")
    assert "keep **this" in strip_ansi(capsys.readouterr().out)


def test_clive_and_ref_text_are_not_markdown_styled(capsys):
    with _XmlTerminalFilter(color=True) as terminal_filter:
        terminal_filter.feed("<clive>fs: **2 ops**</clive>")
        terminal_filter.feed(
            '<response><ref type="file" path="a">**a**</ref></response>'
        )
    plain = strip_ansi(capsys.readouterr().out)
    assert "fs: **2 ops**" in plain
    assert "**a**" in plain


def test_streaming_table_rerenders_each_jsonl_row():
    class DynamicOutput(io.StringIO):
        def __init__(self):
            super().__init__()
            self.tables = []

        def replace_output(self, previous, current):
            self.tables.append((previous, current))

    output = DynamicOutput()
    with (
        redirect_stdout(output),
        _XmlTerminalFilter(color=True) as terminal_filter,
    ):
        terminal_filter.feed("<response><table>\n")
        terminal_filter.feed('{"Name":"alpha","Count":2}\n')
        terminal_filter.feed('{"Name":"beta","Count":3}\n')
        terminal_filter.feed("</table></response>")
    assert len(output.tables) == 2
    assert "| beta  |     3 |" in output.tables[-1][1]


def test_header_and_meta_fragment_render_with_color(tmp_path, capsys):
    class SignedOut:
        is_authenticated = False

    print_header(SignedOut(), tmp_path, "codex", "model", color=False)
    render_meta_fragments((
        '<clive><span color="#FF69B4">cache hit</span></clive>\n',
    ))
    output = capsys.readouterr().out
    assert "auth     signed out" in output
    assert "\x1b[38;2;255;105;180mcache hit" in output
