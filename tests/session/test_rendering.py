import io
import json
import os
import re
from contextlib import redirect_stdout

import pyte
import pytest

from clive.output_artifacts import write_output
from clive.providers.http import Cancellation
from clive.providers.http import RequestCancelled
from clive.providers.transcript import TranscriptWriter
from clive.session import rendering
from clive.session.exchange import consume_response
from clive.session.path_display import PathDisplay
from clive.session.rendering import _highlight_batch
from clive.session.rendering import call_message
from clive.session.rendering import command_output_reference
from clive.session.rendering import mark_local_presentation
from clive.session.rendering import print_header
from clive.session.rendering import ResponsePresentation
from clive.session.rendering import startup_files_display_message
from clive.session.rendering import startup_files_message
from clive.session.rendering import tail_meta_log
from clive.session.rendering import tool_call_display_message
from clive.session.rendering import tool_call_message
from clive.session.rendering import tool_presentation_journal_message
from clive.session.rendering import tool_result_display
from clive.session.rendering import usage_meta_message
from clive.session.rendering import XmlTerminalFilter
from clive.terminal.input import _screen_position
from clive.terminal.input import _visual_lines
from clive.terminal.output import PlainSessionOutput
from clive.tools.result import ToolResult
from clive.tools.server import FilesystemTool
from clive.tools.server import RipgrepTool

GREY = "38;2;160;160;160"
CODE = "38;2;209;154;102"
CYAN = "38;2;86;182;194"
GREEN = "38;2;120;200;140"
SECONDARY = "38;2;120;120;120"


class FilenoTextStream:
    def __init__(self, binary_stream):
        self._binary_stream = binary_stream

    def write(self, text):
        return self._binary_stream.write(text.encode())

    def flush(self):
        self._binary_stream.flush()

    def fileno(self):
        return self._binary_stream.fileno()


REASONING = "38;2;85;85;85"
QUOTE = "38;2;120;120;120"
HEADING = "1;38;2;220;220;220"
PYGMENTS_STYLE = "one-dark"


def _xml_terminal_filter(*args, **kwargs):
    return XmlTerminalFilter(*args, pygments_style=PYGMENTS_STYLE, **kwargs)


def MarkdownStyler(width=80):
    return rendering.MarkdownStyler(width, PYGMENTS_STYLE)


def display_xml(fragment, color, base_directory=None, *, output=None):
    return rendering.display_xml(
        fragment, color, PYGMENTS_STYLE, base_directory, output=output
    )


def replay_transcript(meta_path, color, stream):
    return rendering.replay_transcript(meta_path, color, PYGMENTS_STYLE, stream)


def render_jsonl_records(records):
    return rendering.render_jsonl_records(records, PYGMENTS_STYLE)


def strip_ansi(text):
    text = re.sub(r"\x1b]8;;.*?\x1b\\", "", text)
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def text_of(operations):
    """The styled text operations append, ignoring any repaint."""
    return "".join(
        operation[1] for operation in operations if operation[0] == "text"
    )


def repaints_in(operations):
    return [operation for operation in operations if operation[0] == "repaint"]


def render(chunks, style=GREY, width=80):
    styler = MarkdownStyler(width)
    operations = []
    for chunk in chunks:
        operations.extend(styler.feed(chunk, style))
    operations.extend(styler.flush(style))
    return text_of(operations)


def test_complete_words_stream_immediately_and_the_last_word_waits():
    # The unfinished last word may still grow into a path or URL, so it
    # is held until the character that ends it arrives.
    styler = MarkdownStyler()
    streamed = text_of(styler.feed("partial sentence", GREY))
    assert strip_ansi(streamed) == "partial "
    assert strip_ansi(text_of(styler.flush(GREY))) == "sentence"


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


def test_unlabeled_fence_adds_boundary_and_uses_the_flat_code_color():
    output = render(["before\n```\nx = 1\n", "```\nafter\n"])
    assert strip_ansi(output) == "before\nx = 1\n\nafter\n"
    assert "\x1b[0;38;2;209;154;102mx = 1\n" in output


_BASH_FENCE_DOCUMENT = """\
before
```bash
echo ok
```
after
"""


@pytest.mark.parametrize("split", range(len(_BASH_FENCE_DOCUMENT) + 1))
def test_bash_fence_boundary_survives_every_two_chunk_split(split):
    document = _BASH_FENCE_DOCUMENT
    chunks = [document[:split], document[split:]]

    assert strip_ansi(render(chunks)) == "before\necho ok\n\nafter\n"


@pytest.mark.parametrize(
    "chunk_size",
    [
        # Two chunks are already covered by the split test above.
        *range(1, (len(_BASH_FENCE_DOCUMENT) + 1) // 2),
        len(_BASH_FENCE_DOCUMENT),
    ],
)
def test_bash_fence_boundary_survives_fixed_size_chunks(chunk_size):
    document = _BASH_FENCE_DOCUMENT
    chunks = [
        document[start : start + chunk_size]
        for start in range(0, len(document), chunk_size)
    ]

    assert strip_ansi(render(chunks)) == "before\necho ok\n\nafter\n"


@pytest.mark.parametrize("ending", ["\n", ""])
@pytest.mark.parametrize(
    "closing", ["```", "``` ", "```   ", "```\t", "``` \t  "]
)
def test_bash_fence_closing_whitespace_is_normalized(closing, ending):
    document = f"```bash\necho ok\n{closing}{ending}"

    assert strip_ansi(render([document])) == "echo ok\n\n"


@pytest.mark.parametrize(
    "info",
    [
        "",
        "bash",
        "sh",
        "shell",
        "zsh",
        "fish",
        "console",
        "BASH",
        "bash linenos",
        "unknown-language",
    ],
)
def test_fence_info_variants_keep_a_visible_boundary(info):
    document = f"```{info}\necho ok\n```\n"

    assert strip_ansi(render([document])) == "echo ok\n\n"


@pytest.mark.parametrize(
    "code_line",
    ["echo ```", "```echo", "  ```", "\t```", "`", "``", "printf '%s' '```'"],
)
def test_close_like_code_lines_do_not_hide_the_real_boundary(code_line):
    document = f"```bash\n{code_line}\n```\n"

    assert strip_ansi(render([document])) == f"{code_line}\n\n"


@pytest.mark.parametrize("opening", ["```", "````", "`````"])
@pytest.mark.parametrize("extra", [0, 1, 3])
@pytest.mark.parametrize("ending", ["\n", " \t", " \t\n"])
def test_matching_or_longer_fence_closes_block(opening, extra, ending):
    closing = opening + "`" * extra
    document = f"{opening}python\npass\n{closing}{ending}"

    assert strip_ansi(render(list(document))) == "pass\n\n"


@pytest.mark.parametrize("info", ["", "markdown", "unknown-language"])
@pytest.mark.parametrize("indent", ["", "  "])
@pytest.mark.parametrize("size", [1, 2, 3, 7, 4096])
def test_nested_fence_stays_literal_and_following_markdown_resumes(
    info, indent, size
):
    body = "```python\nprint(1)\n```\n````not-a-closer\n"
    document = (
        f"{indent}````{info}\n"
        + "".join(f"{indent}{line}\n" for line in body.splitlines())
        + f"{indent}````\n## After\n**bold**\n"
        + "```python\npass\n```\n"
    )
    chunks = [document[i : i + size] for i in range(0, len(document), size)]

    # Markdown highlighting can repaint earlier lines when an inner fence
    # closes. Exercise the display path, which also appends fresh repaint text.
    stream = io.StringIO()
    with _xml_terminal_filter(
        color=True, stream=PlainSessionOutput(stream)
    ) as terminal_filter:
        terminal_filter.feed("<response>")
        for chunk in chunks:
            terminal_filter.feed(chunk)
        terminal_filter.feed("</response>")
    output = stream.getvalue()

    assert strip_ansi(output) == body + "\nAfter\nbold\npass\n\n"
    assert f"\x1b[0;{HEADING}mAfter\n" in output
    assert f"\x1b[0;1;{GREY}mbold" in output


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        ("```bash\n```\n", "\n"),
        ("```bash\n\n```\n", "\n\n"),
        ("```bash\necho ok\n```", "echo ok\n\n"),
        (
            "```bash\none\n```\n```bash\ntwo\n```\n```bash\nthree\n```\n",
            "one\n\ntwo\n\nthree\n\n",
        ),
        (
            "start\n```bash\none\n```\nmiddle\n```bash\ntwo\n```\nend\n",
            "start\none\n\nmiddle\ntwo\n\nend\n",
        ),
    ],
)
def test_fence_layout_variants_keep_visible_boundaries(document, expected):
    assert strip_ansi(render([document])) == expected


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
    assert "\x1b]8;;http://x/y\x1b\\" in output
    assert "\x1b]8;;\x1b\\" in output


@pytest.mark.parametrize(
    "target", ["javascript:alert", "https://bad host/path"]
)
def test_unsafe_markdown_link_target_remains_plain_text(target):
    output = render([f"[docs]({target})\n"])

    assert strip_ansi(output) == "docs\n"
    assert "\x1b]8;;" not in output


def hyperlinks_in(text):
    """Each (target, visible label) pair the text links."""
    pattern = r"\x1b]8;;([^\x1b]+)\x1b\\(.*?)\x1b]8;;\x1b\\"
    return [
        (target, strip_ansi(label))
        for target, label in re.findall(pattern, text)
    ]


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A working directory holding clive/session/loop.py and clive/app.py."""
    (tmp_path / "clive" / "session").mkdir(parents=True)
    (tmp_path / "clive" / "session" / "loop.py").write_text("")
    (tmp_path / "clive" / "app.py").write_text("")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_existing_path_reference_links_to_the_file(project):
    output = render(["see clive/session/loop.py:120, then stop\n"])

    loop_uri = (project / "clive" / "session" / "loop.py").as_uri()
    assert strip_ansi(output) == "see clive/session/loop.py:120, then stop\n"
    assert hyperlinks_in(output) == [(loop_uri, "clive/session/loop.py:120")]
    assert f"\x1b[0;4;{CYAN}mclive/session/loop.py:120" in output


def test_missing_path_reference_stays_plain_text(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    output = render(["see clive/session/loop.py:120, then stop\n"])

    assert strip_ansi(output) == "see clive/session/loop.py:120, then stop\n"
    assert "\x1b]8;;" not in output


@pytest.mark.parametrize("size", [1, 2, 3, 5])
def test_path_reference_split_across_chunks_still_links(project, size):
    document = "(clive/app.py) and clive/app.py:3:9.\n"
    chunks = [document[i : i + size] for i in range(0, len(document), size)]

    output = render(chunks)

    app_uri = (project / "clive" / "app.py").as_uri()
    assert strip_ansi(output) == document
    assert hyperlinks_in(output) == [
        (app_uri, "clive/app.py"),
        (app_uri, "clive/app.py:3:9"),
    ]


def test_code_span_holding_one_existing_path_renders_as_a_linked_code_span(
    project,
):
    output = render(["open `clive/app.py:12` or `a:b`\n"])

    app_uri = (project / "clive" / "app.py").as_uri()
    assert strip_ansi(output) == "open clive/app.py:12 or a:b\n"
    assert hyperlinks_in(output) == [(app_uri, "clive/app.py:12")]
    assert f"\x1b[0;4;{CODE}mclive/app.py:12" in output
    assert f"\x1b[0;{CODE}ma:b" in output


def test_markdown_link_line_suffix_is_dropped_from_the_file_target(project):
    output = render([
        "[loop](clive/session/loop.py#L120) [app](clive/app.py:7)\n"
    ])

    assert strip_ansi(output) == "loop app\n"
    assert hyperlinks_in(output) == [
        ((project / "clive" / "session" / "loop.py").as_uri(), "loop"),
        ((project / "clive" / "app.py").as_uri(), "app"),
    ]


@pytest.mark.parametrize(
    ("text", "links"),
    [
        (
            "see https://example.com/x.\n",
            [("https://example.com/x", "https://example.com/x")],
        ),
        (
            "(https://example.com/~a*b*)\n",
            [("https://example.com/~a*b*", "https://example.com/~a*b*")],
        ),
        (
            "https://en.wikipedia.org/wiki/A_(b), mailto:a@b.c;\n",
            [
                (
                    "https://en.wikipedia.org/wiki/A_(b)",
                    "https://en.wikipedia.org/wiki/A_(b)",
                ),
                ("mailto:a@b.c", "mailto:a@b.c"),
            ],
        ),
    ],
)
def test_bare_url_links_without_trailing_punctuation(text, links):
    output = render([text])

    assert strip_ansi(output) == text
    assert hyperlinks_in(output) == links


@pytest.mark.usefixtures("project")
def test_path_inside_a_fence_is_not_linked():
    output = render(["```\ncat clive/app.py\n```\n"])

    assert strip_ansi(output) == "cat clive/app.py\n\n"
    assert "\x1b]8;;" not in output


@pytest.mark.usefixtures("project")
def test_path_inside_a_pipe_table_cell_is_not_linked():
    output = render(["| File |\n| --- |\n| clive/app.py |\n\nclive/app.py\n"])

    assert "clive/app.py" in strip_ansi(output.split("\n\n")[0])
    # Only the paragraph after the table links the path.
    assert len(hyperlinks_in(output)) == 1


@pytest.mark.usefixtures("project")
def test_no_color_streams_an_unfinished_path_without_holding_it():
    output = io.StringIO()
    with _xml_terminal_filter(color=False, stream=output) as terminal_filter:
        terminal_filter.feed("<response>see clive/ap")
        streamed = output.getvalue()
        terminal_filter.feed("p.py</response>")

    assert streamed == "see clive/ap"
    assert output.getvalue() == "see clive/app.py\n"


@pytest.mark.usefixtures("project")
def test_linked_path_occupies_only_its_label_width():
    output = render(["ab clive/app.py cd"])

    assert "\x1b]8;;file:" in output
    # Only "ab ", "clive/app.py", and " cd" take columns: 18 in all.
    assert _screen_position(output, 20, 0) == (0, 18)
    assert len(_visual_lines(output, 20)) == 1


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
        if text.startswith("\x1b]8;;", index):
            end = text.find("\x1b\\", index)
            assert end >= 0
            index = end + 2
            continue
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


@pytest.mark.parametrize(
    "text",
    ["tail is **open", "no closer `here\nnext line\n"],
    ids=["flush", "newline"],
)
def test_unclosed_marker_resolves_literally(text):
    output = render([text])
    assert strip_ansi(output) == text


def test_marker_left_open_past_limit_streams_literally():
    styler = MarkdownStyler()
    head = text_of(styler.feed("**" + "x" * 300, GREY))
    tail = text_of(styler.flush(GREY))
    assert "x" * 300 in strip_ansi(head + tail)


KEYWORD = "\x1b[38;2;198;120;221m"
COMMENT = "\x1b[38;2;127;132;142m"
# Java lexes an unterminated /* confidently as division, so its opening
# line is shown in the wrong color until the closing line corrects it.
RECOLORING = "```java\n/* a\nb */\nint x;\n```\n"


def test_each_code_line_is_highlighted_as_soon_as_it_arrives():
    styler = MarkdownStyler(80)

    first = text_of(styler.feed("```python\ndef f(x):\n", GREY))

    assert strip_ansi(first) == "def f(x):\n"
    assert f"{KEYWORD}def" in first

    operations = styler.feed("    return x * 2\n```\n", GREY)

    assert strip_ansi(text_of(operations)) == "    return x * 2\n\n"
    assert f"{KEYWORD}return" in text_of(operations)
    assert repaints_in(operations) == []


def test_indented_closing_fence_is_consumed():
    styler = MarkdownStyler(80)

    rendered = text_of(
        styler.feed("  ```diff\n--- a/file\n+++ b/file\n  ```\n", GREY)
    )

    assert "```" not in strip_ansi(rendered)


def test_indented_diff_fence_emits_pygments_colors(capsys):
    fragment = (
        '<clive markdown="true">  ```diff\n--- a/file\n+++ b/file\n'
        "@@ -1 +1 @@\n-before\n+after\n  ```\n</clive>"
    )

    display_xml(fragment, color=True)

    rendered = capsys.readouterr().out
    assert "\x1b[38;2;224;108;117m-before" in rendered
    assert "\x1b[38;2;152;195;121m+after" in rendered
    assert "```" not in strip_ansi(rendered)


def test_fs_patch_result_emits_pygments_colors_through_live_path(capsys):
    output = """# fs

- **execution:** sequential

## change — applied

Files: 1

- notes.txt — applied
- **diff:**
  ```diff
  --- notes.txt
  +++ notes.txt
  @@ -1 +1 @@
  -before
  +after
  ```
"""

    fragment = tool_call_display_message(
        "fs", output, arguments='{"key":"change-notes"}'
    )
    display_xml(fragment, color=True)

    rendered = capsys.readouterr().out
    assert "\x1b[38;2;224;108;117m-before" in rendered
    assert "\x1b[38;2;152;195;121m+after" in rendered
    assert "```" not in strip_ansi(rendered)


def test_configured_pygments_style_changes_code_colors():
    document = "```python\ndef answer():\n    return 42\n```\n"

    one_dark = text_of(
        rendering.MarkdownStyler(80, "one-dark").feed(document, GREY)
    )
    monokai = text_of(
        rendering.MarkdownStyler(80, "monokai").feed(document, GREY)
    )

    assert strip_ansi(one_dark) == strip_ansi(monokai)
    assert one_dark != monokai


def test_lines_are_held_back_while_the_lexer_reports_an_open_construct():
    styler = MarkdownStyler(80)

    opened = styler.feed("```javascript\n/* a\n", GREY)

    assert text_of(opened) == ""

    closed = styler.feed("b */\nx = 1;\n```\n", GREY)

    assert strip_ansi(text_of(closed)) == "/* a\nb */\nx = 1;\n\n"
    assert f"{COMMENT}/* a" in text_of(closed)
    assert repaints_in(closed) == []


def test_recolored_lines_are_repainted_before_the_block_closes():
    styler = MarkdownStyler(80)

    assert repaints_in(styler.feed("```java\n/* a\n", GREY)) == []

    repaints = repaints_in(styler.feed("b */\n", GREY))

    assert len(repaints) == 1
    _, previous, whole, fresh = repaints[0]
    assert previous == "/* a\n"
    assert strip_ansi(whole) == "/* a\nb */\n"
    assert strip_ansi(fresh) == "b */\n"
    assert f"{COMMENT}/* a" in whole


@pytest.mark.parametrize(
    "document",
    [
        "```\nplain text\n```\n",
        "```notalanguage\nx = 1\n```\n",
        "```python\nx = 1\n",
        "```python\ndef f():\n    return 1\n```\n",
    ],
)
def test_stable_languages_never_ask_for_a_repaint(document):
    styler = MarkdownStyler(80)
    operations = [*styler.feed(document, GREY), *styler.flush(GREY)]

    assert repaints_in(operations) == []


def test_toml_code_fence_is_syntax_highlighted():
    document = "[session]\ninput_tokens = 42\n"

    output = render([f"```toml\n{document}```\n"])

    assert strip_ansi(output) == f"{document}\n"
    assert "\x1b[" in output


def test_a_repaint_is_ordered_before_the_text_that_follows_it():
    styler = MarkdownStyler(80)

    operations = styler.feed(f"{RECOLORING}after\n", GREY)

    kinds = [operation[0] for operation in operations]
    assert kinds.count("repaint") == 1
    assert kinds.index("repaint") < len(kinds) - 1
    assert kinds[-1] == "text"
    assert strip_ansi(operations[-1][1]).endswith("after\n")


def test_long_block_stays_fully_highlighted_despite_batched_relexing():
    body = "".join(f"value{n} = {n}\n" for n in range(120))

    output = render([f"```python\n{body}```\n"])

    assert strip_ansi(output) == f"{body}\n"
    assert output.count(f"\x1b[{CODE}m") == 120


@pytest.mark.parametrize(
    ("line_count", "batch"), [(1, 1), (24, 1), (48, 2), (240, 10)]
)
def test_relex_batch_grows_with_the_block(line_count, batch):
    assert _highlight_batch(line_count) == batch


def _capture_replacements(document, monkeypatch, *, lines):
    monkeypatch.setattr(
        os, "get_terminal_size", lambda *_: os.terminal_size((80, lines))
    )
    replacements = []

    class Replaceable(io.StringIO):
        supports_replace_output = True

        def replace_output(self, previous, current):
            replacements.append((previous, current))

    output = Replaceable()
    with _xml_terminal_filter(color=True, stream=output) as rendering:
        for index in range(0, len(document), 3):
            rendering.feed(document[index : index + 3])
    return replacements, output.getvalue()


def test_streamed_colors_that_already_match_are_not_repainted(monkeypatch):
    document = "<response>```python\nx = 1\ny = 2\n```\n</response>"

    replacements, shown = _capture_replacements(document, monkeypatch, lines=24)

    assert replacements == []
    assert f"\x1b[{CODE}m1" in shown


def test_colors_a_later_line_changes_are_repainted(monkeypatch):
    document = f"<response>{RECOLORING}</response>"

    replacements, shown = _capture_replacements(document, monkeypatch, lines=24)

    assert len(replacements) == 1
    previous, current = replacements[0]
    assert previous == "/* a\n"
    assert strip_ansi(current) == "/* a\nb */\n"
    assert strip_ansi(shown).endswith("int x;\n\n")


def test_block_taller_than_the_screen_is_not_repainted(monkeypatch):
    filler = "".join(f"line {n}\n" for n in range(20))
    document = f"<response>```java\n/* a\n{filler}b */\n```\n</response>"

    replacements, shown = _capture_replacements(document, monkeypatch, lines=6)

    assert replacements == []
    # The correction is lost, but every line is still shown exactly once.
    assert strip_ansi(shown).endswith(f"/* a\n{filler}b */\n\n")


def test_unclosed_fence_styles_rest_as_code():
    output = render(["```\ncode line\n", "more\n"])
    assert strip_ansi(output) == "code line\nmore\n"
    assert "\x1b[0;38;2;209;154;102mcode line\n" in output


def screen_of(operations):
    """What a terminal that replaces output in place ends up showing."""
    screen = ""
    for operation in operations:
        if operation[0] == "text":
            screen += operation[1]
        elif operation[0] == "table":
            _, previous, current, _final = operation
            assert screen.endswith(previous)
            screen = screen[: len(screen) - len(previous)] + current
    return screen


def last_table(operations):
    return [op for op in operations if op[0] == "table"][-1][2]


def styled_operations(chunks, width=80):
    styler = MarkdownStyler(width)
    operations = []
    for chunk in chunks:
        operations.extend(styler.feed(chunk, GREY))
    operations.extend(styler.flush(GREY))
    return operations


PIPE_TABLE = (
    "Intro\n| Name | Count |\n|------|------:|\n| alpha | 2 |\n| beta | 3 |\n"
)


def test_pipe_table_streamed_by_character_matches_one_chunk():
    whole = styled_operations([PIPE_TABLE])
    by_character = styled_operations(list(PIPE_TABLE))

    assert last_table(by_character) == last_table(whole)
    assert strip_ansi(screen_of(by_character)) == strip_ansi(screen_of(whole))
    assert strip_ansi(screen_of(whole)) == (
        "Intro\n"
        "+-------+-------+\n"
        "| Name  | Count |\n"
        "+-------+-------+\n"
        "| alpha |     2 |\n"
        "| beta  |     3 |\n"
        "+-------+-------+\n"
    )


def test_pipe_table_redraws_after_each_row_and_marks_its_end():
    tables = [
        operation
        for operation in styled_operations([PIPE_TABLE])
        if operation[0] == "table"
    ]

    assert [operation[3] for operation in tables] == [False, False, False, True]
    assert "beta" not in tables[1][2]
    assert "beta" in tables[2][2]


def test_pipe_line_without_delimiter_row_renders_literally():
    document = "| a | b |\nnot a delimiter\n"

    operations = styled_operations(list(document))

    assert strip_ansi(screen_of(operations)) == document
    assert not [op for op in operations if op[0] == "table"]


def test_header_without_leading_pipe_is_not_a_table():
    document = "a | b\n--- | ---\n"

    operations = styled_operations([document])

    assert strip_ansi(screen_of(operations)) == document
    assert not [op for op in operations if op[0] == "table"]


def test_pipe_table_alignment_markers_align_columns():
    document = "| Left | Center | Right |\n|:--|:-:|--:|\n| a | b | c |\n"

    lines = strip_ansi(screen_of(styled_operations([document]))).splitlines()

    assert lines[1] == "| Left | Center | Right |"
    assert lines[3] == "| a    |   b    |     c |"


def test_pipe_table_escaped_pipe_is_literal_cell_text():
    document = "| a | b |\n|---|---|\n| x \\| y | z |\n"

    lines = strip_ansi(screen_of(styled_operations([document]))).splitlines()

    assert lines[3] == "| x | y | z |"
    assert lines[1] == "| a     | b |"


def test_pipe_table_cells_render_without_inline_styling():
    document = "| a |\n|---|\n| **b** |\n"

    lines = strip_ansi(screen_of(styled_operations([document]))).splitlines()

    assert lines[3] == "| **b** |"


def test_pipe_table_ends_at_the_following_paragraph():
    document = "| a |\n|---|\n| 1 |\nafter **bold**\n"

    screen = screen_of(styled_operations([document]))

    assert (
        strip_ansi(screen) == "+---+\n| a |\n+---+\n| 1 |\n+---+\nafter bold\n"
    )
    assert f"\x1b[0;1;{GREY}mbold" in screen


def test_pipe_table_without_body_rows_draws_its_header():
    document = "| a | b |\n|---|---|\n\nnext\n"

    assert strip_ansi(screen_of(styled_operations([document]))) == (
        "+---+---+\n| a | b |\n+---+---+\n\nnext\n"
    )


def test_pipe_table_inside_a_fence_is_code():
    document = "```\n| a |\n|---|\n| 1 |\n```\n"

    operations = styled_operations([document])

    assert strip_ansi(screen_of(operations)) == "| a |\n|---|\n| 1 |\n\n"
    assert not [op for op in operations if op[0] == "table"]


def test_flush_mid_table_renders_the_rows_received():
    styler = MarkdownStyler()
    operations = styler.feed("| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4", GREY)
    operations.extend(styler.flush(GREY))

    assert strip_ansi(screen_of(operations)).splitlines()[3:5] == [
        "| 1 | 2 |",
        "| 3 | 4 |",
    ]
    assert operations[-1][0] == "table"
    assert operations[-1][3] is True


def test_pipe_table_too_wide_for_the_terminal_shows_its_source():
    document = "| a | b | c |\n|---|---|---|\n| 1 | 2 | 3 |\n"

    screen = screen_of(styled_operations([document], width=8))

    assert strip_ansi(screen) == document


def test_pipe_table_is_written_once_when_output_cannot_be_replaced(capsys):
    display_xml(f"<response>{PIPE_TABLE}after</response>", color=True)

    shown = strip_ansi(capsys.readouterr().out)
    assert shown.count("| alpha |     2 |") == 1
    assert shown.endswith("+-------+-------+\nafter\n")


def test_pipe_table_is_replaced_in_place_as_rows_arrive():
    class Replaceable(io.StringIO):
        supports_replace_output = True

        def __init__(self):
            super().__init__()
            self.replacements = []

        def replace_output(self, previous, current):
            self.replacements.append((previous, current))

    output = Replaceable()
    with _xml_terminal_filter(color=True, stream=output) as terminal_filter:
        for character in f"<response>{PIPE_TABLE}</response>":
            terminal_filter.feed(character)

    assert [
        strip_ansi(pair[1]).count("\n") for pair in output.replacements
    ] == [3, 5, 6]
    assert output.replacements[1][0] == output.replacements[0][1]


def test_none_base_style_resets_instead_of_coloring():
    output = render(["plain **bold**"], style=None)
    assert strip_ansi(output) == "plain bold"
    assert "\x1b[0mplain " in output
    assert "\x1b[0;1mbold" in output


def test_tool_output_formats_payloads_and_escapes_xml():
    output = "# fs\n\n## list — ok\n\n<two> & three\n"

    assert tool_call_message("fs", output) == (
        '<clive markdown="true"># fs\n\n## list — ok\n\n'
        "&lt;two&gt; &amp; three\n</clive>"
    )


def test_fs_tool_output_renders_markdown(capsys):
    output = "# fs\n\n- **path:** notes.txt\n\n```text\nhello\n```\n"

    display_xml(tool_call_message("fs", output), color=True)

    rendered = strip_ansi(capsys.readouterr().out)
    assert rendered == "fs\n\n- path: notes.txt\n\nhello\n\n"


def test_non_fs_json_results_remain_json():
    output = json.dumps({
        "results": [
            {"title": "Parkade engineering work", "updated": "2026-08-18"}
        ]
    })

    fragment = tool_call_message("parkade_search", output)

    assert "Parkade engineering work" in fragment
    assert "parkade_search" not in fragment
    assert '"results": [' in fragment
    assert '"title": "Parkade engineering work"' in fragment


def test_running_status_is_active_not_failed():
    fragment = tool_call_message("run", '{"status":"running","id":"ABC"}')

    assert '<span color="#56B6C2">  \u25cf running</span>' in fragment
    assert "\u2717" not in fragment


def test_ps_result_renders_as_a_terminal_process_table():
    output = json.dumps({
        "jobs": [
            {
                "id": "ABC",
                "name": "run",
                "status": "running",
                "elapsed_seconds": 5.25,
                "output_bytes": 15,
                "output_file": "command_outputs/ABC_output.log",
                "command": "python -m pytest tests/session/test_background.py",
            }
        ]
    })

    fragment = tool_call_message("ps", output)

    assert "ID   NAME  STATUS   ELAPSED  BYTES  OUTPUT FILE" in fragment
    assert "ABC  run   running  5.250s   15" in fragment
    assert "python -m pytest tests/session/test_background.py" in fragment
    assert "jobs:" not in fragment


def test_ps_result_shows_every_job_with_long_commands():
    jobs = [
        {
            "id": f"job-{index}",
            "name": "subagent",
            "status": "running",
            "elapsed_seconds": 5.25,
            "output_bytes": 0,
            "output_file": f"command_outputs/{index}_output.log",
            "command": f"task {index}: " + "long prompt " * 10,
        }
        for index in range(7)
    ]

    fragment = tool_call_display_message("ps", json.dumps({"jobs": jobs}))

    assert fragment is not None
    for job in jobs:
        assert job["id"] in fragment
        assert job["command"] in fragment


def test_tool_less_ps_hides_structured_metadata_and_keeps_job_details():
    result = json.dumps({
        "jobs": [
            {
                "id": "job-1",
                "name": "run",
                "status": "running",
                "elapsed_seconds": 1,
                "output_bytes": 5,
                "output_file": "command_outputs/job.log",
                "command": {"secret": "opaque-command-data"},
            }
        ]
    })

    fragment = tool_call_display_message("ps", result)

    assert "job-1" in fragment
    assert "running" in fragment
    assert "opaque-command-data" not in fragment


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        ({"error": "invalid job selection"}, "invalid job selection"),
        ({"acknowledged": [], "unknown": ["missing"]}, "missing"),
        (
            {"acknowledged": ["complete"], "unknown": ["missing"]},
            "Acknowledged: complete",
        ),
    ],
)
def test_tool_less_ack_displays_failures_without_structured_payload(
    result, reason
):
    fragment = tool_call_display_message("ack", json.dumps(result))

    assert fragment is not None
    assert reason in fragment
    assert '"unknown"' not in fragment
    assert '"error"' not in fragment


def test_ripgrep_result_uses_compact_match_lines():
    output = json.dumps({
        "status": "ok",
        "truncated": False,
        "matches": [
            {
                "path": "clive/app.py",
                "line": 42,
                "column": 7,
                "text": "def run():",
                "submatches": [{"start": 4, "end": 7, "text": "run"}],
            }
        ],
    })

    assert tool_call_display_message("ripgrep", output) == (
        "<clive>clive/app.py:42:7:def run():</clive>"
    )


def test_successful_command_result_displays_only_raw_output():
    output = json.dumps({
        "status": "ok",
        "command": "jaq -- . users.json",
        "exit_code": 0,
        "output_path": "command_outputs/query_output.log",
    })

    assert tool_call_display_message(
        "json_query", output, arguments='{"key":"query-users"}'
    ) == (
        "<clive><command-output "
        'path="command_outputs/query_output.log"/></clive>'
    )


def test_filtered_result_displays_raw_and_filtered_output():
    output = json.dumps({
        "status": "ok",
        "raw_output_path": "command_outputs/raw_output.log",
        "output_path": "command_outputs/filtered_output.log",
    })

    assert tool_call_display_message("run", output) == (
        '<clive><command-output path="command_outputs/raw_output.log"/>'
        '<command-output path="command_outputs/filtered_output.log"/></clive>'
    )


@pytest.mark.parametrize("status", ["failed", "timeout", "interrupted"])
def test_command_result_displays_raw_output_regardless_of_status(status):
    output = json.dumps({
        "status": status,
        "exit_code": 2,
        "reason": "command reported a problem",
        "output_path": "command_outputs/check_output.log",
    })

    fragment = tool_call_display_message(
        "run", output, arguments='{"key":"run-check"}'
    )

    assert (
        '<command-output path="command_outputs/check_output.log"/>' in fragment
    )
    assert "run-check:" in fragment


def test_fs_read_of_command_output_renders_markdown():
    arguments = json.dumps({
        "key": "read-lint-output",
        "ops": [
            {
                "key": "read-lint-output",
                "op": "read",
                "path": "/session/command_outputs/abc_output.log",
            }
        ],
    })

    rendered = tool_call_display_message(
        "fs", "text result containing ANSI", arguments=arguments
    )
    assert (
        rendered == '<clive markdown="true">text result containing ANSI</clive>'
    )


def test_failed_command_result_uses_operation_key_once():
    output = json.dumps({"status": "failed", "stderr": "file not found\n"})

    assert tool_call_display_message(
        "json_query", output, arguments='{"key":"query-users"}'
    ) == (
        '<clive><span color="#E06C75">query-users: error: '
        "file not found</span></clive>"
    )


def test_failed_ripgrep_result_displays_partial_matches_and_error():
    output = json.dumps({
        "status": "failed",
        "exit_code": 2,
        "stderr": "another file is unreadable",
        "matches": [
            {
                "path": "readable.txt",
                "line": 3,
                "column": 1,
                "text": "needle here",
            }
        ],
    })

    fragment = tool_call_display_message(
        "ripgrep", output, arguments='{"key":"search-files"}'
    )

    assert "readable.txt:3:1:needle here" in fragment
    assert "search-files: error: another file is unreadable" in fragment


def test_file_tool_result_omits_what_the_call_line_already_showed():
    output = "# fs\n\n- **execution:** sequential\n\n## read — ok\n"

    assert tool_call_message("fs", output) == (
        '<clive markdown="true">## read — ok\n</clive>'
    )


def test_search_result_shows_count_and_retains_every_match():
    tool = RipgrepTool(None)
    matches = [
        {"path": "example.py", "line": line, "column": 1, "text": "match"}
        for line in range(1, 6)
    ]
    output = ToolResult.from_details({"status": "ok", "matches": matches})

    preview = tool_result_display(tool, {}, output)
    journal = tool.present({}, output).render()

    assert "5 matches" in preview
    assert "example.py:1:1:match" not in preview
    assert "Full context: prefix.log" in preview
    assert "example.py:5:1:match" in journal


@pytest.mark.parametrize("status", ["failed", "timeout", "interrupted"])
def test_incomplete_search_result_keeps_all_partial_matches(status):
    tool = RipgrepTool(None)
    matches = [
        {"path": "example.py", "line": line, "column": 1, "text": "match"}
        for line in range(1, 6)
    ]
    output = ToolResult.from_details(
        {"status": status, "matches": matches}, failed=True
    )

    preview = tool_result_display(tool, {}, output)

    assert "example.py:5:1:match" in preview
    assert "lines in prefix.log" not in preview


def test_search_summary_clips_long_query_without_changing_details():
    tool = RipgrepTool(None)
    long_line = "x" * 150
    output = ToolResult.from_details({
        "status": "ok",
        "matches": [
            {"path": "example.py", "line": 1, "column": 1, "text": long_line}
        ],
    })

    preview = tool_result_display(tool, {"pattern": long_line}, output)

    assert long_line not in preview
    assert "..." in preview
    assert "1 match" in preview
    assert long_line in tool.present({}, output).render()


def test_fs_live_preview_keeps_full_journal():
    tool = FilesystemTool(None)
    content = (
        "# fs\n\n- **execution:** sequential\n\n## read — ok\n"
        "- **path:** example.py\n\n```python\nfirst\nsecond\nthird\n```\n"
    )
    details = {
        "fs_display": [
            {
                "markdown": content,
                "compact_markdown": "Read example.py (whole file)",
                "raw_output_paths": [],
            }
        ]
    }
    output = ToolResult(content, details=details)

    arguments = {"ops": [{"key": "read", "op": "read", "path": "example.py"}]}
    preview = tool_result_display(tool, arguments, output)

    assert "Read example.py" in preview
    assert "third" not in preview
    assert "Full context: prefix.log" in preview
    assert "third" in tool.present({}, output).render()


@pytest.mark.parametrize(
    ("name", "arguments", "result"),
    [
        (
            "tool_result_retention",
            {"call_id": "call_123", "disposition": "keep"},
            '{"status":"keep"}',
        ),
        (
            "ack",
            {"key": "ack-job", "ids": ["job-1"]},
            '{"acknowledged":["job-1"],"unknown":[]}',
        ),
    ],
    ids=["keep-retention", "ack"],
)
def test_bookkeeping_call_and_result_are_hidden(
    capsys, name, arguments, result
):
    display_xml(call_message(name, json.dumps(arguments)), color=True)

    assert capsys.readouterr().out == ""
    assert tool_call_display_message(name, result) is None


def test_summarize_retention_call_shows_only_short_summary(capsys):
    arguments = json.dumps({
        "call_id": "call_123",
        "disposition": "summarize",
        "summary": "Three compiler errors.",
    })

    display_xml(call_message("tool_result_retention", arguments), color=True)

    rendered = capsys.readouterr().out
    assert strip_ansi(rendered) == "Three compiler errors.\n"
    assert f"\x1b[0;{GREY}mThree compiler errors." in rendered


def test_tool_calls_render_structured_arguments_without_json(capsys):
    arguments = json.dumps({
        "ops": [
            {
                "key": "read",
                "op": "read",
                "path": "notes.txt",
                "start_line": 10,
                "end_line": 20,
                "line_numbers": True,
                "echo": True,
            },
            {
                "key": "change",
                "op": "patch",
                "document": (
                    "*** Begin Patch\n*** Update File: notes.txt\n*** End Patch"
                ),
            },
        ]
    })

    display_xml(call_message("fs", arguments), color=True)

    rendered = strip_ansi(capsys.readouterr().out)
    assert rendered == (
        "read: read path=notes.txt start_line=10 end_line=20 "
        "line_numbers=true echo=true\n"
        "change: patch paths=notes.txt\n"
    )
    assert '"ops"' not in rendered


def test_generic_tool_call_does_not_dump_arguments(capsys):
    arguments = json.dumps({
        "key": "extract-review",
        "url": "https://example.com/article",
        "expect": {"expected_lines": 280, "expected_time": 15},
        "background": True,
    })

    display_xml(call_message("kagi_kagi_extract", arguments), color=True)

    rendered = capsys.readouterr().out
    assert strip_ansi(rendered) == (
        "extract-review: kagi_kagi_extract "
        "url=https://example.com/article expected_lines=280 timeout=15 "
        "background=true\n"
    )
    assert f"\x1b[0;{REASONING}m expected_lines=280 timeout=15" in rendered
    assert f"\x1b[0;{REASONING}m background=true" in rendered


@pytest.mark.parametrize("color", [False, True])
def test_nested_tool_arguments_are_summarized(capsys, color):
    arguments = json.dumps({
        "key": "inspect-remote",
        "server": "github",
        "tool": "read",
        "arguments": {"payload": "private-structured-content"},
    })

    display_xml(call_message("mcp_call", arguments), color=color)

    rendered = strip_ansi(capsys.readouterr().out)
    assert "inspect-remote" in rendered
    assert "github" in rendered
    assert "read" in rendered
    assert "private-structured-content" not in rendered
    assert '"arguments"' not in rendered


@pytest.mark.parametrize("color", [False, True])
def test_malformed_call_does_not_display_arguments(capsys, color):
    fragment = (
        '<call name="inspect">{"payload":"private&broken"}</call>'
        "<response>following response</response>"
    )

    display_xml(fragment, color=color)

    rendered = strip_ansi(capsys.readouterr().out)
    assert "inspect" in rendered
    assert "private" not in rendered
    assert "following response" in rendered


@pytest.mark.parametrize("color", [False, True])
def test_deeply_nested_call_is_rejected_without_crashing(capsys, color):
    arguments = "[" * 10000 + "]" * 10000

    display_xml(call_message("inspect", arguments), color=color)

    rendered = strip_ansi(capsys.readouterr().out)
    assert "inspect" in rendered
    assert "invalid" in rendered
    assert "[[[" not in rendered


@pytest.mark.parametrize("color", [False, True])
def test_unregistered_tool_error_remains_readable(capsys, color):
    output = json.dumps({"error": "tool was not offered: unavailable"})
    fragment = tool_call_display_message("multi_tool_use_parallel", output)

    display_xml(fragment, color=color)

    rendered = strip_ansi(capsys.readouterr().out)
    assert "tool was not offered: unavailable" in rendered
    assert '"error"' not in rendered


def test_json_query_call_shows_exact_filter_and_path_on_one_line(capsys):
    arguments = json.dumps({
        "key": "extract-user-names",
        "filter": ".users[] | .name",
        "path": "command outputs/users.json",
        "expect": {"expected_lines": 10},
    })

    display_xml(call_message("json_query", arguments), color=True)

    assert strip_ansi(capsys.readouterr().out) == (
        "extract-user-names: json_query filter='.users[] | .name' "
        "path='command outputs/users.json' expected_lines=10\n"
    )


def test_run_call_renders_as_a_shell_quoted_command(capsys):
    arguments = json.dumps({
        "key": "diff-working-tree",
        "command": ["git", "diff", "two words"],
        "cwd": "/workspace/repo",
    })

    display_xml(call_message("run", arguments), color=True)

    assert strip_ansi(capsys.readouterr().out) == (
        "diff-working-tree: git diff 'two words' cwd=/workspace/repo\n"
    )


def test_run_call_escapes_control_characters_on_one_line(capsys):
    arguments = json.dumps({
        "key": "show-colors",
        "command": ["printf", "\x1b[31mred\x1b[0m\ngreen\n"],
        "expect": {"expected_lines": 2},
    })

    display_xml(call_message("run", arguments), color=True)

    assert strip_ansi(capsys.readouterr().out) == (
        'show-colors: printf "\\u001b[31mred\\u001b[0m\\ngreen\\n" '
        "expected_lines=2\n"
    )


def test_glob_batch_shows_one_compact_invocation(capsys):
    arguments = json.dumps({
        "ops": [
            {"key": "tree", "op": "glob", "path": ".", "pattern": "**/*.py"},
            {"key": "spec", "op": "glob", "path": "spec", "pattern": "*.md"},
        ]
    })

    display_xml(call_message("fs", arguments), color=True)

    assert strip_ansi(capsys.readouterr().out) == (
        "inspect: read/glob count=2\n"
    )


@pytest.mark.parametrize("color", [True, False])
def test_read_call_shows_range_without_resource_limits(capsys, color):
    arguments = json.dumps({
        "ops": [
            {
                "key": "read-source",
                "op": "read",
                "path": "source.py",
                "start_line": 15,
                "end_line": 55,
            }
        ],
        "expect": {"expected_bytes": 20000},
    })

    display_xml(call_message("fs", arguments), color=color)

    assert strip_ansi(capsys.readouterr().out) == (
        "read-source: read path=source.py start_line=15 end_line=55\n"
    )


def test_compact_read_call_with_registered_tool():
    stream = io.StringIO()
    tool = FilesystemTool(None)
    arguments = json.dumps({
        "ops": [{"key": "inspect", "op": "read", "path": "source.py"}],
        "expect": {"expected_bytes": 10000},
    })

    with _xml_terminal_filter(
        color=True, stream=stream, tool_resolver=lambda _name: tool
    ) as terminal:
        terminal.feed(call_message("fs", arguments))

    assert strip_ansi(stream.getvalue()) == "inspect: read path=source.py\n"


def test_preformatted_file_result_without_registered_tool_is_displayed():
    body = "\n".join(str(number) for number in range(10))
    output = f"# fs\n\n## read — ok\n\n```text\n{body}\n```\n"
    arguments = json.dumps({"ops": [{"key": "read", "op": "read"}]})

    assert tool_call_display_message("fs", output, arguments=arguments) == (
        tool_call_message("fs", output)
    )
    assert body in tool_call_message("fs", output)


def test_successful_file_read_markdown_is_replayed(tmp_path):
    output = "# fs\n\n## read — ok\n\n```text\nalpha\nbeta\n```\n"
    transcript = tmp_path / "prefix.log"
    transcript.write_text(
        tool_presentation_journal_message(
            tool_call_message("fs", output),
            tool_call_display_message("fs", output),
        )
        + "\n"
    )
    rendered = io.StringIO()

    replay_transcript(transcript, color=True, stream=rendered)

    assert "alpha" in rendered.getvalue()
    assert "beta" in rendered.getvalue()
    assert "alpha\nbeta" in transcript.read_text()


def test_failed_file_read_remains_visible():
    output = json.dumps({
        "results": [
            {
                "key": "read",
                "status": "failed",
                "path": "missing.txt",
                "reason": "file is missing",
            }
        ]
    })

    fragment = tool_call_display_message("fs", output)

    assert fragment is not None
    assert "file is missing" in fragment


def test_tool_result_shows_the_session_root_as_a_sigil(tmp_path):
    session = tmp_path / "20260821T0326Z_ABCDEFGH_session"
    read_output = session / "read_outputs" / "read_a.md"
    output = f"# fs\n\n## read \u2014 ok\n\n- **output_path:** {read_output}\n"
    path_display = PathDisplay(session, tmp_path / "cache" / "clive")

    fragment = tool_call_message("fs", output, path_display)

    assert "$SESSION_PATH/read_outputs/read_a.md" in fragment
    assert str(session) not in fragment


def test_tool_result_shows_the_managed_tool_root_as_a_sigil(tmp_path):
    tools = tmp_path / "cache" / "clive"
    executable = tools / "ripgrep" / "ripgrep-15.2.0-linux-x64" / "rg"
    output = json.dumps({"command": f"{executable} --files .", "status": "ok"})
    path_display = PathDisplay(tmp_path / "session", tools)

    fragment = tool_call_message("ripgrep", output, path_display)

    assert "$CLIVE_TOOLS/ripgrep/ripgrep-15.2.0-linux-x64/rg" in fragment
    assert str(tools) not in fragment


def test_shell_tool_output_replays_from_its_reference(tmp_path, capsys):
    output_path = tmp_path / "command_outputs" / "AAAAAAAA_output.log"
    output_path.parent.mkdir()
    write_output(output_path, COLORED_OUTPUT.encode(), kind="terminal")
    output = json.dumps({
        "key": "run",
        "status": "ok",
        "exit_code": 0,
        "output_path": str(output_path),
    })

    fragment = tool_call_message("run", output)

    assert "\x1b" not in fragment
    assert (
        '<command-output path="command_outputs/AAAAAAAA_output.log"' in fragment
    )
    assert "✓ ok · exit 0" in fragment
    display_xml(fragment, color=True, base_directory=tmp_path)
    rendered = capsys.readouterr().out
    assert COLORED_OUTPUT in rendered
    assert "\ufffd" not in rendered


COLORED_OUTPUT = "\x1b[31mred\x1b[0m\nplain\n"


def test_command_output_replays_the_bytes_the_command_wrote(tmp_path, capsys):
    """Colors and cursor motion survive because the file holds bytes."""
    write_output(
        tmp_path / "AAAAAAAA_output.log",
        COLORED_OUTPUT.encode(),
        kind="terminal",
    )
    fragment = command_output_reference(
        tmp_path / "AAAAAAAA_output.log", len(COLORED_OUTPUT.encode()), 200_000
    )

    display_xml(fragment, color=True, base_directory=tmp_path)

    assert capsys.readouterr().out == COLORED_OUTPUT


def test_command_output_replays_non_utf8_bytes_without_decoding(
    tmp_path, capsysbinary
):
    output = b"\x1b[31mred\xff\x1b[0m\n"
    write_output(tmp_path / "AAAAAAAA_output.log", output, kind="terminal")
    fragment = command_output_reference(tmp_path / "AAAAAAAA_output.log")

    display_xml(fragment, color=True, base_directory=tmp_path)

    assert capsysbinary.readouterr().out == output


def test_command_output_replays_only_the_bytes_that_were_shown(
    tmp_path, capsys
):
    write_output(
        tmp_path / "AAAAAAAA_output.log", b"123456789012345", kind="terminal"
    )
    fragment = command_output_reference(
        tmp_path / "AAAAAAAA_output.log", 10, 10
    )

    display_xml(fragment, color=True, base_directory=tmp_path)

    output = capsys.readouterr().out
    assert output == "1234567890\n[output truncated at 10 bytes]\n"


@pytest.mark.parametrize(
    "path", ["/etc/passwd", "../outside.log", "sub/../../outside.log"]
)
def test_command_output_refuses_paths_outside_the_session(
    tmp_path, capsys, path
):
    """A transcript can come from elsewhere, so its paths are untrusted."""
    (tmp_path.parent / "outside.log").write_text("secret\n")
    session = tmp_path / "session"
    session.mkdir()

    display_xml(
        f'<command-output path="{path}" max-bytes="99" bytes="99"/>',
        color=True,
        base_directory=session,
    )

    output = capsys.readouterr().out
    assert "secret" not in output
    assert "command output unavailable" in output


def test_command_output_reports_a_missing_file_without_failing(
    tmp_path, capsys
):
    display_xml(
        '<command-output path="gone.log" max-bytes="5" bytes="5"/>',
        color=True,
        base_directory=tmp_path,
    )

    assert "command output unavailable: gone.log" in capsys.readouterr().out


def test_command_output_uses_terminal_descriptor_without_buffer(tmp_path):
    output_path = tmp_path / "output.log"
    command_bytes = b"\x1b[31mred\xff\x1b[0m\n"
    write_output(output_path, command_bytes, kind="terminal")

    with open(tmp_path / "terminal.log", "w+b") as terminal:
        stream = FilenoTextStream(terminal)
        with redirect_stdout(stream):
            display_xml(
                '<command-output path="output.log"/>',
                color=True,
                base_directory=tmp_path,
            )
        terminal.seek(0)
        rendered = terminal.read()

    assert rendered == command_bytes


def provider_events(reasoning, text, *, chunk_size):
    for start in range(0, len(reasoning), chunk_size):
        yield {
            "type": "reasoning",
            "text": reasoning[start : start + chunk_size],
        }
    for start in range(0, len(text), chunk_size):
        yield {"type": "text", "text": text[start : start + chunk_size]}
    yield {"type": "content_end"}
    return {"output": []}


def test_escaped_provider_stream_is_journaled_verbatim_and_fenced():
    answer = (
        "Run:\n\n```\nsudo tee /etc/x > /dev/null <<'EOF'\n"
        "* soft nofile 4096\nEOF\n```\ndone && ok\n"
    )
    prefix = io.BytesIO()
    output = io.StringIO()

    with redirect_stdout(output):
        consume_response(
            provider_events("", answer, chunk_size=5),
            ResponsePresentation(
                prefix, color=True, pygments_style=PYGMENTS_STYLE
            ),
            Cancellation(),
        )

    assert prefix.getvalue().decode() == (
        "<response>Run:\n\n```\nsudo tee /etc/x &gt; /dev/null "
        "&lt;&lt;'EOF'\n* soft nofile 4096\nEOF\n```\ndone &amp;&amp; ok\n"
        "</response>\n\n"
    )
    rendered = output.getvalue()
    assert f"\x1b[0;{CODE}msudo tee /etc/x > /dev/null <<'EOF'\n" in rendered
    assert "\x1b[0m<response>" not in rendered
    assert "done && ok" in strip_ansi(rendered)


def test_provider_failure_closes_the_session_transcript():
    def events():
        yield {"type": "text", "text": "partial <answer>"}
        message = "provider failed"
        raise RuntimeError(message)

    prefix = io.BytesIO()
    output = io.StringIO()
    with pytest.raises(RuntimeError, match="provider failed"):
        consume_response(
            events(),
            ResponsePresentation(
                prefix,
                color=False,
                pygments_style=PYGMENTS_STYLE,
                output=output,
            ),
            Cancellation(),
        )

    assert prefix.getvalue() == (
        b"<response>partial &lt;answer&gt;</response>\n\n"
    )
    assert output.getvalue() == "partial <answer>\n"


@pytest.mark.parametrize("show_first", [False, True])
def test_cancelled_provider_events_do_not_enter_the_session_transcript(
    show_first,
):
    cancel = Cancellation()
    closed = []

    def events():
        try:
            if show_first:
                yield {"type": "text", "text": "visible"}
            cancel.cancel()
            yield {"type": "text", "text": "discarded"}
        finally:
            closed.append(True)

    prefix = io.BytesIO()
    output = io.StringIO()
    with pytest.raises(RequestCancelled):
        consume_response(
            events(),
            ResponsePresentation(
                prefix,
                color=False,
                pygments_style=PYGMENTS_STYLE,
                output=output,
            ),
            cancel,
        )

    expected = b"<response>visible</response>\n\n" if show_first else b""
    assert prefix.getvalue() == expected
    assert output.getvalue() == ("visible\n" if show_first else "")
    assert closed


def test_provider_content_boundaries_keep_separate_transcript_elements():
    def events():
        yield {"type": "text", "text": "first"}
        yield {"type": "content_end"}
        yield {"type": "text", "text": "second"}
        return {"output": []}

    prefix = io.BytesIO()
    response = consume_response(
        events(),
        ResponsePresentation(
            prefix, color=False, pygments_style=PYGMENTS_STYLE, display=False
        ),
        Cancellation(),
    )

    assert prefix.getvalue() == (
        b"<response>first</response>\n<response>second</response>\n\n"
    )
    assert response == {"output": []}


def test_transcript_of_every_hazardous_character_never_degrades():
    hazards = "a < b > c & d \" e ' f \x01\x07\x1b g ]]> h \ud800 i\n"
    replaced = chr(0xFFFD)
    shown = f"a < b > c & d \" e ' f {replaced * 3} g ]]> h {replaced} i\n"
    output = io.StringIO()

    with redirect_stdout(output):
        with _xml_terminal_filter(color=True) as terminal_filter:
            events = provider_events(hazards, hazards, chunk_size=1)
            transcript = TranscriptWriter()
            for event in events:
                terminal_filter.feed(transcript.format(event))

    rendered = output.getvalue()
    # A degraded filter would pass the remaining escaped XML through raw.
    assert strip_ansi(rendered).count(shown) == 2
    assert f"\x1b[0;{REASONING}m" in rendered
    assert "&lt;" not in rendered
    assert "&amp;" not in rendered
    assert "<response>" not in rendered
    assert "<reasoning>" not in rendered


def test_escaped_response_wrapper_renders_as_literal_text():
    output = io.StringIO()
    with redirect_stdout(output):
        with _xml_terminal_filter(color=True) as terminal_filter:
            terminal_filter.feed(
                "<response>&lt;response&gt;inner&lt;/response&gt;</response>"
            )

    assert strip_ansi(output.getvalue()) == "<response>inner</response>\n"


def test_malformed_xml_degrades_to_raw_output():
    output = io.StringIO()
    with redirect_stdout(output):
        with _xml_terminal_filter(color=True) as terminal_filter:
            terminal_filter.feed("<response>ok ")
            terminal_filter.feed("& broken</wrong>")
            terminal_filter.feed(" tail")

    plain = strip_ansi(output.getvalue())
    assert "ok " in plain
    assert "& broken</wrong>" in plain
    assert " tail" in plain


@pytest.mark.parametrize(
    ("fragment", "expected"),
    [
        ("<response>a &lt;b&gt; c</response>", "a <b> c\n"),
        ("<response>**bold** `x`</response>", "**bold** `x`\n"),
        (
            (
                '<clive><span color="#E06C75">failed</span> '
                '<ref type="url" href="https://example.com">Docs</ref></clive>'
            ),
            "failed Docs\n",
        ),
    ],
)
def test_no_color_prints_decoded_text_without_escapes(fragment, expected):
    output = io.StringIO()
    with _xml_terminal_filter(color=False, stream=output) as terminal_filter:
        terminal_filter.feed(fragment)

    assert output.getvalue() == expected


@pytest.mark.parametrize("display_mode", ["stream", "replay"])
@pytest.mark.parametrize(
    "user_text",
    ["first\nsecond", "x" * 80, "x" * 81, "界" * 41, "first\n\nlast"],
)
def test_user_band_fills_wrapped_rows_without_styling_output(
    tmp_path, display_mode, user_text
):
    transcript = tmp_path / "prefix.log"
    document = (
        f"<user>{user_text}</user>\n"
        "<reasoning>thinking</reasoning>\n"
        "<response>answer</response>"
    )
    transcript.write_text(document)
    output = io.StringIO()
    if display_mode == "stream":
        with _xml_terminal_filter(color=True, stream=output) as terminal_filter:
            for character in document:
                terminal_filter.feed(character)
    else:
        replay_transcript(transcript, color=True, stream=output)

    screen = pyte.Screen(80, 10)
    pyte.Stream(screen).feed(output.getvalue().replace("\n", "\r\n"))
    user_rows = _visual_lines(user_text, 80)
    assert [line.rstrip() for line in screen.display[: len(user_rows)]] == (
        user_rows
    )
    for row in range(len(user_rows)):
        assert {screen.buffer[row][column].bg for column in range(80)} == {
            "183f48"
        }
        for column in range(80):
            cell = screen.buffer[row][column]
            if cell.data.strip():
                assert cell.fg == "56b6c2"
    thinking_row = len(user_rows)
    assert screen.display[thinking_row].rstrip() == "thinking"
    assert screen.buffer[thinking_row][0].fg == "555555"
    assert screen.buffer[thinking_row][0].bg == "default"
    assert screen.display[thinking_row + 1].rstrip() == "answer"
    assert screen.buffer[thinking_row + 1][0].bg == "default"


def test_user_attachment_reference_keeps_band_and_link():
    output = io.StringIO()
    with _xml_terminal_filter(color=True, stream=output) as terminal_filter:
        terminal_filter.feed(
            '<user><ref type="url" href="https://example.com">'
            "attachment</ref> question</user>"
        )
    assert "https://example.com" in output.getvalue()
    screen = pyte.Screen(80, 3)
    pyte.Stream(screen).feed(output.getvalue().replace("\n", "\r\n"))
    assert screen.display[0].rstrip() == "attachment question"
    assert {screen.buffer[0][column].bg for column in range(80)} == {"183f48"}
    assert screen.buffer[0][0].underscore
    assert not screen.buffer[0][11].underscore


def test_user_input_without_color_preserves_text():
    output = io.StringIO()
    with _xml_terminal_filter(color=False, stream=output) as terminal_filter:
        terminal_filter.feed("<user>first\nsecond</user>")
    assert output.getvalue() == "first\nsecond\n"


def test_no_color_malformed_xml_degrades_to_raw_text():
    output = io.StringIO()
    with _xml_terminal_filter(color=False, stream=output) as terminal_filter:
        terminal_filter.feed("<response>ok ")
        terminal_filter.feed("</wrong> & tail")

    assert output.getvalue() == "ok </wrong> & tail\n"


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


def test_usage_message_accepts_no_cache_write_count():
    usage = {
        "input_tokens": 10,
        "output_tokens": 2,
        "input_tokens_details": {"cached_tokens": 3},
    }

    assert "cache write 0" in usage_meta_message(usage)


def test_jsonl_records_summarize_untyped_clive_text(capsys):
    fragment = '<clive><span color="#FF69B4">cache hit</span></clive>'
    record = json.dumps({
        "role": "developer",
        "content": [{"type": "input_text", "text": fragment}],
    })

    render_jsonl_records((record,))

    output = capsys.readouterr().out
    assert "session history" in output
    assert "<clive" not in output


def test_jsonl_assistant_markdown_renders_styled(capsys):
    record = json.dumps({
        "type": "message",
        "role": "assistant",
        "content": [
            {"type": "output_text", "text": "use **a < b** && `x > y`"}
        ],
    })

    render_jsonl_records((record,))

    output = capsys.readouterr().out
    assert strip_ansi(output) == "use a < b && x > y\n"
    assert f"\x1b[0;1;{GREY}ma < b" in output
    assert f"\x1b[0;{CODE}mx > y" in output


def test_tool_output_renders_literal_markdown():
    output = "# fs.read\n\n```python\nvalue = 1\n```\n"

    rendered = tool_call_message("fs", output)

    assert "# fs.read\n\n```python\nvalue = 1\n```" in rendered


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
    with _xml_terminal_filter(color=True) as terminal_filter:
        terminal_filter.feed("<response>keep **this")
        terminal_filter.feed("</wrong>")
    assert "keep **this" in strip_ansi(capsys.readouterr().out)


def test_clive_and_ref_text_are_not_markdown_styled(capsys):
    with _xml_terminal_filter(color=True) as terminal_filter:
        terminal_filter.feed("<clive>fs: **2 ops**</clive>")
        terminal_filter.feed(
            '<response><ref type="file" path="a">**a**</ref></response>'
        )
    plain = strip_ansi(capsys.readouterr().out)
    assert "fs: **2 ops**" in plain
    assert "**a**" in plain


def test_url_ref_renders_terminal_hyperlink(capsys):
    display_xml(
        '<response><ref type="url" href="https://example.com/docs">'
        "Docs</ref></response>",
        color=True,
    )

    rendered = capsys.readouterr().out
    assert strip_ansi(rendered) == "Docs\n"
    assert "\x1b]8;;https://example.com/docs\x1b\\" in rendered
    assert "\x1b]8;;\x1b\\" in rendered


def test_file_ref_renders_terminal_hyperlink(tmp_path, capsys):
    path = tmp_path / "local file.py"
    display_xml(
        f'<response><ref type="file" path="{path}">File</ref></response>',
        color=True,
    )

    rendered = capsys.readouterr().out
    assert strip_ansi(rendered) == "File\n"
    assert f"\x1b]8;;{path.as_uri()}\x1b\\" in rendered
    assert "\x1b]8;;\x1b\\" in rendered


def test_relative_markdown_link_renders_file_hyperlink(tmp_path, capsys):
    previous_directory = os.getcwd()
    os.chdir(tmp_path)
    try:
        display_xml(
            "<response>[Notes](docs/local notes.md)</response>", color=True
        )
    finally:
        os.chdir(previous_directory)

    rendered = capsys.readouterr().out
    target = (tmp_path / "docs/local notes.md").as_uri()
    assert strip_ansi(rendered) == "Notes\n"
    assert f"\x1b]8;;{target}\x1b\\" in rendered


def test_unsafe_url_ref_remains_plain_text(capsys):
    display_xml(
        '<response><ref type="url" href="javascript:alert">'
        "Docs</ref></response>",
        color=True,
    )

    rendered = capsys.readouterr().out
    assert strip_ansi(rendered) == "Docs\n"
    assert "\x1b]8;;" not in rendered


def test_malformed_xml_closes_open_terminal_hyperlink():
    output = io.StringIO()
    with _xml_terminal_filter(color=True, stream=output) as terminal_filter:
        terminal_filter.feed(
            '<response><ref type="url" href="https://example.com">Docs'
        )
        terminal_filter.feed("</wrong>")

    rendered = output.getvalue()
    assert "\x1b]8;;https://example.com\x1b\\" in rendered
    assert "\x1b]8;;\x1b\\" in rendered


def test_clive_messages_are_muted_but_explicit_status_is_not(capsys):
    display_xml(
        '<clive>routine <span color="#E06C75">failed</span></clive>', color=True
    )

    rendered = capsys.readouterr().out
    assert f"\x1b[{SECONDARY}mroutine " in rendered
    assert "\x1b[38;2;224;108;117mfailed" in rendered


def test_header_and_meta_fragment_render_with_color(tmp_path, capsys):
    class SignedOut:
        is_authenticated = False

    print_header(SignedOut(), tmp_path, "codex", "model", "high", color=False)
    transcript = tmp_path / "prefix.log"
    transcript.write_text(
        mark_local_presentation(
            '<clive><span color="#FF69B4">cache hit</span></clive>\n'
        )
    )
    replay = io.StringIO()
    replay_transcript(transcript, color=True, stream=replay)
    output = capsys.readouterr().out + replay.getvalue()
    assert "effort   high" in output
    assert "auth     signed out" in output
    assert "\x1b[38;2;255;105;180mcache hit" in output


def test_replay_transcript_uses_current_rendering(tmp_path):
    transcript = tmp_path / "prefix.log"
    transcript.write_text(
        "<user>question</user>\n<response>**recent**</response>\n"
    )
    output = io.StringIO()

    replay_transcript(transcript, color=True, stream=output)

    screen = pyte.Screen(80, 3)
    pyte.Stream(screen).feed(output.getvalue().replace("\n", "\r\n"))
    assert [line.rstrip() for line in screen.display] == [
        "question",
        "recent",
        "",
    ]
    assert screen.buffer[0][0].fg == "56b6c2"
    assert screen.buffer[0][0].bg == "183f48"
    assert f"\x1b[0;1;{GREY}mrecent" in output.getvalue()


@pytest.mark.parametrize("color", [False, True])
@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        (
            "run",
            {
                "key": "request",
                "command": ["curl", "--data", '{"data":"opaque-command"}'],
            },
            "curl",
        ),
        (
            "mcp_call",
            {"key": "query", "json_query_filter": '{"data":"opaque-filter"}'},
            "mcp_call",
        ),
    ],
)
def test_legacy_call_hides_structured_command_and_filter_arguments(
    tmp_path, color, name, arguments, expected
):
    fragment = call_message(name, json.dumps(arguments))
    live = io.StringIO()
    display_xml(fragment, color, output=live)
    transcript = tmp_path / "prefix.log"
    transcript.write_text(fragment)
    replay = io.StringIO()

    replay_transcript(transcript, color=color, stream=replay)

    for output in (live.getvalue(), replay.getvalue()):
        rendered = strip_ansi(output)
        assert expected in rendered
        assert "opaque-command" not in rendered
        assert "opaque-filter" not in rendered
    assert "opaque-" in transcript.read_text()


@pytest.mark.parametrize("color", [False, True])
def test_legacy_call_safely_displays_invalid_structured_fields(tmp_path, color):
    calls = [
        call_message(
            "mcp_call",
            json.dumps({"key": "query", '{"private":"field-secret"}': 1}),
        ),
        call_message(
            "fs",
            json.dumps({
                "ops": [{"key": "read", "op": {"private": "op-secret"}}]
            }),
        ),
    ]
    output = io.StringIO()
    transcript = tmp_path / "prefix.log"
    transcript.write_text("\n".join(calls))

    replay_transcript(transcript, color=color, stream=output)

    rendered = strip_ansi(output.getvalue())
    assert "query" in rendered
    assert "read" in rendered
    assert "field-secret" not in rendered
    assert "op-secret" not in rendered


@pytest.mark.parametrize("color", [False, True])
def test_replay_summarizes_old_structured_tool_result(tmp_path, color):
    transcript = tmp_path / "prefix.log"
    result = json.dumps({
        "servers": [
            {
                "name": "sample",
                "status": "connected",
                "server_info": {"icon": "opaque-icon-payload"},
            }
        ]
    })
    transcript.write_text(
        call_message("mcp_status", "{}")
        + f"\n<clive>{result}</clive>\n"
        + "<response>visible response</response>\n"
    )
    output = io.StringIO()

    replay_transcript(transcript, color=color, stream=output)

    rendered = strip_ansi(output.getvalue())
    assert "mcp_status" in rendered
    assert "session history" in rendered
    assert "opaque-icon-payload" not in rendered
    assert "visible response" in rendered


def test_jsonl_rendering_summarizes_historical_structured_tool_result(capsys):
    payload = json.dumps({
        "error": "clipboard unavailable",
        "metadata": {"icon": "opaque-legacy-icon"},
    })
    record = json.dumps({
        "role": "developer",
        "content": [
            {"type": "input_text", "text": f"<clive>{payload}</clive>"}
        ],
    })

    render_jsonl_records((record,))

    rendered = strip_ansi(capsys.readouterr().out)
    assert "session history" in rendered
    assert "opaque-legacy-icon" not in rendered


def test_tool_less_paste_never_replays_an_unmarked_artifact():
    result = json.dumps({
        "status": "ok",
        "output_path": "command_outputs/private.log",
    })

    fragment = tool_call_display_message("paste", result)

    assert "paste: error: invalid reference result" in fragment
    assert "<command-output" not in fragment


@pytest.mark.parametrize("color", [False, True])
@pytest.mark.parametrize(
    "prefix", ["connection failed", "[1] connection failed"]
)
def test_replay_summarizes_untyped_error_with_structured_body(
    tmp_path, color, prefix
):
    transcript = tmp_path / "prefix.log"
    payload = json.dumps({"server_info": {"icon": "opaque-legacy-icon"}})
    transcript.write_text(
        f"<clive>{prefix}\nresponse body:\n{payload}</clive>\n"
        "<response>visible response</response>\n"
    )
    output = io.StringIO()

    replay_transcript(transcript, color=color, stream=output)

    rendered = strip_ansi(output.getvalue())
    assert "session history" in rendered
    assert "opaque-legacy-icon" not in rendered
    assert "visible response" in rendered


def test_tail_summarizes_old_structured_tool_result(
    tmp_path, monkeypatch, capsys
):
    transcript = tmp_path / "prefix.log"
    result = json.dumps({
        "servers": [{"name": "sample", "status": "connected"}],
        "icon": "opaque-icon-payload",
    })
    transcript.write_text(
        call_message("mcp_status", "{}")
        + f"\n<clive>{result}</clive>\n"
        + "<response>visible response</response>\n"
    )

    def stop(_seconds):
        raise StopIteration

    monkeypatch.setattr("clive.session.rendering.time.sleep", stop)
    with pytest.raises(StopIteration):
        tail_meta_log(transcript, 0.01, PYGMENTS_STYLE)

    rendered = strip_ansi(capsys.readouterr().out)
    assert "mcp_status" in rendered
    assert "session history" in rendered
    assert "opaque-icon-payload" not in rendered
    assert "visible response" in rendered


def test_tail_hides_large_structured_result_across_reads(
    tmp_path, monkeypatch, capsys
):
    transcript = tmp_path / "prefix.log"
    result = json.dumps({"icon": "opaque-marker" * 3000})
    transcript.write_text(
        f"<clive>connection failed\nresponse body:\n{result}</clive>\n"
        "<response>visible response</response>\n"
    )

    def stop(_seconds):
        raise StopIteration

    monkeypatch.setattr("clive.session.rendering.time.sleep", stop)
    with pytest.raises(StopIteration):
        tail_meta_log(transcript, 0.01, PYGMENTS_STYLE)

    rendered = strip_ansi(capsys.readouterr().out)
    assert "session history" in rendered
    assert "opaque-marker" not in rendered
    assert "visible response" in rendered


@pytest.mark.parametrize(
    "payload", ['{"icon":"private-icon"}', '["private-icon"]']
)
def test_replay_hides_inline_structured_error_details(tmp_path, payload):
    transcript = tmp_path / "prefix.log"
    transcript.write_text(
        f"<clive>connection failed: {payload}</clive>\n"
        "<response>visible response</response>\n"
    )
    output = io.StringIO()

    replay_transcript(transcript, color=False, stream=output)

    assert "session history" in output.getvalue()
    assert "private-icon" not in output.getvalue()
    assert "visible response" in output.getvalue()


@pytest.mark.parametrize(
    "payload", ['{"icon":"private-icon"}', '["private-icon"]']
)
def test_tail_hides_inline_structured_error_details_across_chunks(payload):
    output = io.StringIO()
    with _xml_terminal_filter(
        color=False, stream=output, summarize_untrusted_legacy=True
    ) as terminal:
        terminal.feed("<clive>connection failed: ")
        terminal.feed(payload[:1])
        terminal.feed(payload[1:] + "</clive>")
        terminal.feed("<response>visible response</response>")

    assert "session history" in output.getvalue()
    assert "private-icon" not in output.getvalue()
    assert "visible response" in output.getvalue()


def test_replay_and_tail_preserve_ordinary_brace_placeholders(tmp_path):
    message = "unrecognized {repo} placeholder"
    fragment = mark_local_presentation(f"<clive>{message}</clive>")
    transcript = tmp_path / "prefix.log"
    transcript.write_text(fragment)
    replay = io.StringIO()
    replay_transcript(transcript, color=False, stream=replay)

    tail = io.StringIO()
    with _xml_terminal_filter(
        color=False,
        stream=tail,
        summarize_untrusted_legacy=True,
        trust_local_presentations=True,
    ) as terminal:
        split = fragment.index("{") + 1
        terminal.feed(fragment[:split])
        terminal.feed(fragment[split:])

    assert message in replay.getvalue()
    assert message in tail.getvalue()


def test_tail_sanitizes_split_json_and_preserves_native_output(tmp_path):
    command_bytes = b"\x1b[31mcommand output\xff\x1b[0m\n"
    artifact = tmp_path / "output.log"
    write_output(artifact, command_bytes, kind="terminal")
    with (tmp_path / "terminal.log").open("w+b") as raw:
        with _xml_terminal_filter(
            color=True,
            stream=FilenoTextStream(raw),
            base_directory=tmp_path,
            summarize_untrusted_legacy=True,
            trust_local_presentations=True,
        ) as terminal:
            terminal.feed("<response>streamed response </response>")
            terminal.feed("<clive>[")
            terminal.feed('"opaque-structured-payload"')
            terminal.feed("]</clive>")
            terminal.feed(mark_local_presentation("<clive>[notes.txt]</clive>"))
            terminal.feed(command_output_reference(artifact))
        raw.seek(0)
        rendered = raw.read()

    assert b"streamed response" in rendered
    assert b"session history" in rendered
    assert b"opaque-structured-payload" not in rendered
    assert b"[notes.txt]" in rendered
    assert command_bytes in rendered


def test_tail_does_not_display_hidden_audit_fragments(tmp_path):
    artifact = tmp_path / "output.log"
    artifact.write_bytes(b"hidden-command-bytes")
    output = io.StringIO()
    with _xml_terminal_filter(
        color=False,
        stream=output,
        base_directory=tmp_path,
        summarize_untrusted_legacy=True,
    ) as terminal:
        terminal.feed('<clive display="false">')
        terminal.feed("data:image/png;base64,hidden-encoded-body")
        terminal.feed(command_output_reference(artifact))
        terminal.feed("</clive><response>visible response</response>")

    assert "visible response" in output.getvalue()
    assert "hidden-encoded-body" not in output.getvalue()
    assert "hidden-command-bytes" not in output.getvalue()


@pytest.mark.parametrize(
    "header",
    [
        '<span color="#E06C75">failed</span>\n',
        "failed\n",
        "failed\nresponse body:\n",
    ],
)
def test_tail_hides_structured_result_after_status_header(header):
    output = io.StringIO()
    with _xml_terminal_filter(
        color=False, stream=output, summarize_untrusted_legacy=True
    ) as terminal:
        terminal.feed("<response>response before result\n</response>")
        assert "response before result" in output.getvalue()
        terminal.feed(f"<clive>{header}  {{")
        terminal.feed('"server_info":"opaque-legacy-result"}</clive>')
        terminal.feed("<response>response after result</response>")

    rendered = output.getvalue()
    assert "session history" in rendered
    assert "opaque-legacy-result" not in rendered
    assert "response after result" in rendered


def test_tail_summarizes_split_untyped_error_prefix():
    output = io.StringIO()
    with _xml_terminal_filter(
        color=False, stream=output, summarize_untrusted_legacy=True
    ) as terminal:
        terminal.feed("<clive>[")
        terminal.feed("1]")
        terminal.feed(' connection failed\n{"icon":"opaque-result"}</clive>')

    rendered = output.getvalue()
    assert "session history" in rendered
    assert "opaque-result" not in rendered


def test_tail_hides_numeric_json_array_before_later_text():
    output = io.StringIO()
    with _xml_terminal_filter(
        color=False, stream=output, summarize_untrusted_legacy=True
    ) as terminal:
        terminal.feed("<clive>[")
        terminal.feed("1]\n")
        terminal.feed("extra data</clive>")
        terminal.feed("<response>visible response</response>")

    rendered = output.getvalue()
    assert "session history" in rendered
    assert "[1]" not in rendered
    assert "extra data" not in rendered
    assert "visible response" in rendered


@pytest.mark.parametrize(
    "audit",
    [
        '<clive display="false">Startup files read:\ndefault.toml</clive>\n',
        "<clive>Startup files read:\ndefault.toml</clive>\n",
    ],
)
def test_replay_hides_startup_audit_fragments(tmp_path, audit):
    transcript = tmp_path / "prefix.log"
    transcript.write_text(audit + "<response>visible</response>\n")
    output = io.StringIO()

    replay_transcript(transcript, color=True, stream=output)

    rendered = strip_ansi(output.getvalue())
    assert "Startup files read" not in rendered
    assert rendered == "visible\n"


def test_replay_hides_fragment_carrying_a_later_attribute(tmp_path):
    transcript = tmp_path / "prefix.log"
    transcript.write_text(
        '<clive display="false" retention="durable">kept</clive>\n'
        "<response>visible</response>\n"
    )
    output = io.StringIO()

    replay_transcript(transcript, color=True, stream=output)

    assert strip_ansi(output.getvalue()) == "visible\n"


@pytest.mark.parametrize(
    "fragment",
    [
        "<reasoning></reasoning>\n",
        '<call name="ack">{"ids":["job"],"key":"done"}</call>\n',
        '<clive display="false">internal result</clive>\n',
    ],
)
def test_replay_invisible_entry_writes_no_bytes(tmp_path, fragment):
    transcript = tmp_path / "prefix.log"
    transcript.write_text(fragment)
    output = io.StringIO()

    replay_transcript(transcript, color=True, stream=output)

    assert output.getvalue() == ""


def test_replay_invisible_entries_do_not_separate_command_and_thinking(
    tmp_path,
):
    command_bytes = b"\x1b[31mresult\xff\x1b[0m\n\n"
    artifact = tmp_path / "output.log"
    write_output(artifact, command_bytes, kind="terminal")
    transcript = tmp_path / "prefix.log"
    transcript.write_text(
        command_output_reference(artifact)
        + "\n<reasoning></reasoning>\n"
        + '<call name="ack">{"ids":["job"],"key":"done"}</call>\n'
        + '<clive display="false"></clive>\n'
        + "<reasoning>next step</reasoning>\n"
    )
    with (tmp_path / "terminal.log").open("w+b") as terminal:
        replay_transcript(
            transcript, color=True, stream=FilenoTextStream(terminal)
        )
        terminal.seek(0)
        rendered = terminal.read()

    thinking = io.StringIO()
    with _xml_terminal_filter(color=True, stream=thinking) as terminal_filter:
        terminal_filter.feed("<reasoning>next step</reasoning>")
    assert rendered == command_bytes + thinking.getvalue().encode()


def _report_startup_files(instructions):
    return (
        {
            "path": "/repo/AGENTS.md",
            "instructions": False,
            "digest": "123456789abc",
            "model_report_instructions": instructions,
        },
    )


def test_startup_file_display_names_each_file_without_report_contents():
    startup_files = (
        *_report_startup_files("Repository rules.\n"),
        {
            "path": "/shared/treatise.md",
            "instructions": False,
            "digest": "abcdef123456",
            "model_report_instructions": "Programming principles.\n",
        },
    )

    fragment = startup_files_display_message(startup_files)

    assert fragment == (
        "<clive>Reading /repo/AGENTS.md "
        "(additional instructions; whole session)"
        "\nReading /shared/treatise.md "
        "(additional instructions; whole session)</clive>"
    )
    assert "Repository rules." not in fragment
    assert "Programming principles." not in fragment
    assert "abcdef123456" not in fragment


@pytest.mark.parametrize(
    ("metadata", "purpose"),
    [
        ({"instructions": True}, "system prompt"),
        ({"configuration_layer": "default"}, "default configuration"),
        ({"configuration_layer": "user"}, "user configuration overrides"),
        ({"configuration_layer": "project"}, "project configuration overrides"),
        ({"scopes": ("global",)}, "instructions; scope: global"),
        (
            {"scopes": ("/repo",), "compatibility": True},
            "compatibility instructions; scope: /repo",
        ),
        (
            {"scopes": ("global", "/repo/sub")},
            "instructions; scope: global, /repo/sub",
        ),
        (
            {"scopes": ("/repo",), "explicit": True},
            "additional instructions; whole session",
        ),
    ],
)
def test_startup_display_uses_file_role_not_filename(metadata, purpose):
    item = {**_report_startup_files("")[0], **metadata}

    fragment = startup_files_display_message((item,))

    assert fragment == f"<clive>Reading /repo/AGENTS.md ({purpose})</clive>"


def test_startup_display_handles_empty_input_and_discovery_errors():
    assert startup_files_display_message(()) is None
    assert startup_files_display_message((
        {"instruction_error": "Cannot read <rules> & guidance"},
    )) == (
        "<clive>Instruction discovery failed: "
        "Cannot read &lt;rules&gt; &amp; guidance</clive>"
    )


def test_startup_display_escapes_paths_and_scopes():
    item = {
        **_report_startup_files("")[0],
        "path": "/repo/<rules>.md",
        "scopes": ("/repo/a&b",),
    }

    assert startup_files_display_message((item,)) == (
        "<clive>Reading /repo/&lt;rules&gt;.md "
        "(instructions; scope: /repo/a&amp;b)</clive>"
    )


def test_startup_display_shortens_home_paths_and_scopes(monkeypatch):
    monkeypatch.setenv("HOME", "/home/person")
    item = {
        **_report_startup_files("")[0],
        "path": "/home/person/rules.md",
        "scopes": ("global", "/home/person", "/home/person/repo"),
    }

    assert startup_files_display_message((item,)) == (
        "<clive>Reading ~/rules.md (instructions; scope: global, ~, ~/repo)"
        "</clive>"
    )
    item["path"] = "/home/person-other/rules.md"
    fragment = startup_files_display_message((item,))
    assert "Reading /home/person-other/rules.md" in fragment


def test_startup_display_symlink_metadata_survives_target_removal(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    item = {
        **_report_startup_files("")[0],
        "path": str(tmp_path / "<target>.md"),
        "symlink_via": str(tmp_path / "link&name.md"),
        "scopes": ("global",),
    }

    assert startup_files_display_message((item,)) == (
        "<clive>Reading ~/&lt;target&gt;.md [symlink via ~/link&amp;name.md] "
        "(instructions; scope: global)</clive>"
    )


def test_startup_report_styles_only_the_instruction_file():
    startup_files = _report_startup_files("# Rules\n\n- Keep `main` green.\n")
    output = io.StringIO()

    with redirect_stdout(output):
        display_xml(
            startup_files_message(
                startup_files,
                [{"name": "run_a_tool"}],
                "/repo",
                "anthropic",
                "claude-sonnet-4-6",
            ),
            color=True,
        )

    rendered = output.getvalue()
    assert f"\x1b[0;{HEADING}mRules" in rendered
    assert f"\x1b[0;{CODE}mmain" in rendered
    # An underscore is a markdown marker, so a styled audit line would
    # drop it and italicize the name instead.
    assert "run_a_tool" in strip_ansi(rendered)


def test_startup_report_includes_multiple_instruction_files():
    startup_files = (
        *_report_startup_files("Repository rules.\n"),
        {
            "path": "/shared/treatise.md",
            "instructions": False,
            "digest": "abcdef123456",
            "model_report_instructions": "Programming principles.\n",
        },
    )

    fragment = startup_files_message(
        startup_files, None, "/repo", "codex", "gpt-5.6-sol"
    )

    assert fragment.index("/repo/AGENTS.md") < fragment.index(
        "/shared/treatise.md"
    )
    assert "Repository rules." in fragment
    assert "Programming principles." in fragment


def test_startup_report_names_the_triage_model_and_threshold():
    fragment = startup_files_message(
        _report_startup_files("# Rules\n"),
        [{"name": "run_a_tool"}],
        "/repo",
        "anthropic",
        "claude-sonnet-4-6",
    )

    assert (
        "Context Triage: anthropic/claude-sonnet-4-6 classifies results "
        "over 2500 tokens" in fragment
    )


def test_startup_report_omits_triage_without_tools():
    fragment = startup_files_message(
        _report_startup_files("# Rules\n"),
        None,
        "/repo",
        "anthropic",
        "claude-sonnet-4-6",
    )

    assert "Context Triage" not in fragment


def test_replay_hides_a_startup_report_with_instructions(tmp_path):
    fragment = startup_files_message(
        _report_startup_files("# Rules\n"),
        None,
        "/repo",
        "anthropic",
        "claude-sonnet-4-6",
    )
    transcript = tmp_path / "prefix.log"
    transcript.write_text(f"{fragment}\n<response>visible</response>\n")
    output = io.StringIO()

    replay_transcript(transcript, color=True, stream=output)

    assert strip_ansi(output.getvalue()) == "visible\n"


def test_replay_recovers_after_a_malformed_response(tmp_path):
    transcript = tmp_path / "prefix.log"
    transcript.write_text(
        "<response>value < 0</response>\n"
        '<response><span color="#123456">later</span></response>\n'
    )
    output = io.StringIO()

    replay_transcript(transcript, color=True, stream=output)

    rendered = output.getvalue()
    assert "<response>value < 0</response>" in strip_ansi(rendered)
    assert "<span" not in strip_ansi(rendered)
    assert "\x1b[0;38;2;18;52;86mlater" in rendered
