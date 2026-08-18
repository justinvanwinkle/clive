import io
import json
import os
import re
from contextlib import redirect_stdout

import pytest

from clive.session.rendering import _highlight_batch
from clive.session.rendering import _XmlTerminalFilter
from clive.session.rendering import call_message
from clive.session.rendering import command_output_reference
from clive.session.rendering import display_xml
from clive.session.rendering import MarkdownStyler
from clive.session.rendering import print_header
from clive.session.rendering import render_jsonl_records
from clive.session.rendering import render_meta_fragments
from clive.session.rendering import replay_transcript
from clive.session.rendering import tool_call_display_message
from clive.session.rendering import tool_call_message
from clive.session.rendering import usage_meta_message

GREY = "38;2;160;160;160"
CODE = "38;2;209;154;102"
CYAN = "38;2;86;182;194"
GREEN = "38;2;120;200;140"
QUOTE = "38;2;120;120;120"


def strip_ansi(text):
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


def test_plain_text_streams_immediately():
    styler = MarkdownStyler()
    streamed = text_of(styler.feed("partial sentence", GREY))
    assert strip_ansi(streamed) == "partial sentence"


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


def test_unlabeled_fence_drops_markers_and_uses_the_flat_code_color():
    output = render(["before\n```\nx = 1\n", "```\nafter\n"])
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
    head = text_of(styler.feed("**" + "x" * 300, GREY))
    tail = text_of(styler.flush(GREY))
    assert "x" * 300 in strip_ansi(head + tail)


KEYWORD = "\x1b[38;2;198;120;221m"
COMMENT = "\x1b[38;2;127;132;142m"
# Java lexes an unterminated /* confidently as division, so its opening
# line is shown in the wrong color until the closing line corrects it.
RECOLORING = "```java\n/* a\nb */\nint x;\n```\n"
# JavaScript reports the same unterminated comment as an error instead,
# so its lines are held back rather than shown in a color that changes.
HELD_BACK = "```javascript\n/* a\nb */\nx = 1;\n```\n"


def test_each_code_line_is_highlighted_as_soon_as_it_arrives():
    styler = MarkdownStyler(80)

    first = text_of(styler.feed("```python\ndef f(x):\n", GREY))

    assert strip_ansi(first) == "def f(x):\n"
    assert f"{KEYWORD}def" in first

    operations = styler.feed("    return x * 2\n```\n", GREY)

    assert strip_ansi(text_of(operations)) == "    return x * 2\n"
    assert f"{KEYWORD}return" in text_of(operations)
    assert repaints_in(operations) == []


def test_lines_are_held_back_while_the_lexer_reports_an_open_construct():
    styler = MarkdownStyler(80)

    opened = styler.feed("```javascript\n/* a\n", GREY)

    assert text_of(opened) == ""

    closed = styler.feed("b */\nx = 1;\n```\n", GREY)

    assert strip_ansi(text_of(closed)) == "/* a\nb */\nx = 1;\n"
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

    assert strip_ansi(output) == body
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
        def replace_output(self, previous, current):
            replacements.append((previous, current))

    output = Replaceable()
    with redirect_stdout(output), _XmlTerminalFilter(color=True) as rendering:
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
    assert strip_ansi(shown).endswith("int x;\n")


def test_block_taller_than_the_screen_is_not_repainted(monkeypatch):
    filler = "".join(f"line {n}\n" for n in range(20))
    document = f"<response>```java\n/* a\n{filler}b */\n```\n</response>"

    replacements, shown = _capture_replacements(document, monkeypatch, lines=6)

    assert replacements == []
    # The correction is lost, but every line is still shown exactly once.
    assert strip_ansi(shown).endswith(f"/* a\n{filler}b */\n")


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


def test_non_fs_json_results_are_rendered_as_tool_output():
    output = json.dumps({
        "results": [
            {
                "title": "Parkade engineering work",
                "updated": "2026-08-18",
            }
        ]
    })

    fragment = tool_call_message("parkade_search", output)

    assert "Parkade engineering work" in fragment
    assert "parkade_search" in fragment
    assert "results:" in fragment
    assert '"title"' not in fragment


def test_tool_calls_render_structured_arguments_without_json(capsys):
    arguments = json.dumps({
        "ops": [
            {"key": "read", "op": "read", "path": "notes.txt"},
            {
                "key": "change",
                "op": "patch",
                "document": (
                    "*** Begin Patch\n*** Update File: notes.txt\n"
                    "*** End Patch"
                ),
            },
        ]
    })

    display_xml(call_message("fs", arguments), color=True)

    rendered = strip_ansi(capsys.readouterr().out)
    assert rendered == (
        "fs\n  read: read notes.txt\n  change: patch notes.txt\n"
    )
    assert '"ops"' not in rendered


def test_run_call_renders_as_a_shell_quoted_command(capsys):
    arguments = json.dumps({"command": ["git", "diff", "two words"]})

    display_xml(call_message("run", arguments), color=True)

    assert strip_ansi(capsys.readouterr().out) == (
        "run git diff 'two words'\n"
    )


def test_successful_file_read_is_not_echoed_to_live_display():
    arguments = json.dumps({
        "ops": [{"key": "read", "op": "read", "path": "notes.txt"}]
    })
    output = json.dumps({
        "results": [
            {
                "key": "read",
                "status": "ok",
                "path": "notes.txt",
                "content": "alpha\nbeta\n",
            }
        ]
    })

    assert tool_call_display_message("fs", arguments, output) is None
    assert "alpha\nbeta" in tool_call_message("fs", output)


def test_failed_file_read_remains_visible():
    arguments = json.dumps({
        "ops": [{"key": "read", "op": "read", "path": "missing.txt"}]
    })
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

    fragment = tool_call_display_message("fs", arguments, output)

    assert fragment is not None
    assert "file is missing" in fragment


def test_shell_tool_output_replays_from_its_reference(tmp_path, capsys):
    output_path = tmp_path / "command_outputs" / "AAAAAAAA_output.log"
    output_path.parent.mkdir()
    output_path.write_text(COLORED_OUTPUT)
    output = json.dumps({
        "key": "run",
        "status": "ok",
        "exit_code": 0,
        "output": COLORED_OUTPUT,
        "output_path": str(output_path),
        "displayed_bytes": len(COLORED_OUTPUT.encode()),
        "max_output_bytes": 200_000,
    })

    fragment = tool_call_message("run", output)

    assert "\x1b" not in fragment
    assert (
        '<command-output path="command_outputs/AAAAAAAA_output.log"'
        in fragment
    )
    assert 'max-bytes="200000"' in fragment
    assert "run: ok (exit 0)" in fragment
    display_xml(fragment, color=True, base_directory=tmp_path)
    rendered = capsys.readouterr().out
    assert COLORED_OUTPUT in rendered
    assert "\ufffd" not in rendered


def test_replayed_plain_shell_output_does_not_inherit_clive_color(tmp_path):
    output_path = tmp_path / "command_outputs" / "AAAAAAAA_output.log"
    output_path.parent.mkdir()
    output_path.write_text("plain output\n")
    result = json.dumps({
        "results": [
            {
                "key": "shell",
                "status": "ok",
                "output_path": str(output_path),
                "displayed_bytes": len(b"plain output\n"),
                "max_output_bytes": 200_000,
            }
        ]
    })
    transcript = tmp_path / "prefix.log"
    transcript.write_text(f"{tool_call_message('fs', result)}\n")
    output = io.StringIO()

    replay_transcript(transcript, color=True, stream=output)

    rendered = output.getvalue()
    assert f"\x1b[{GREY}mfs: shell ok" in rendered
    assert "\x1b[0mplain output\n" in rendered


def test_tool_output_prefers_semantic_diff():
    output = json.dumps({
        "results": [
            {"key": "patch", "status": "applied", "diff": "--- a\n+++ b\n"}
        ]
    })

    assert tool_call_message("fs", output) == (
        "<clive><diff>--- a\n+++ b\n</diff></clive>"
    )


def test_diff_batch_preserves_shell_output_reference(tmp_path):
    output_path = tmp_path / "command_outputs" / "AAAAAAAA_output.log"
    output_path.parent.mkdir()
    output_path.write_text(COLORED_OUTPUT)
    output = json.dumps({
        "results": [
            {"key": "patch", "status": "applied", "diff": "--- a\n+++ b\n"},
            {
                "key": "tests",
                "status": "ok",
                "output": COLORED_OUTPUT,
                "output_path": str(output_path),
                "displayed_bytes": len(COLORED_OUTPUT.encode()),
                "max_output_bytes": 200_000,
            },
        ]
    })

    fragment = tool_call_message("fs", output)

    assert "\x1b" not in fragment
    assert "\ufffd" not in fragment
    assert (
        '<command-output path="command_outputs/AAAAAAAA_output.log"'
        in fragment
    )


PATCH_DIAGNOSTIC = {
    "path": "/w/probe.py",
    "range": {
        "start": {"line": 1, "character": 4},
        "end": {"line": 1, "character": 16},
    },
    "severity": 1,
    "code": "unresolved-reference",
    "message": "Name `missing_name` used when not defined",
}


def test_diff_result_still_reports_its_diagnostics():
    """A diff used to suppress everything reported beside it."""
    output = json.dumps({
        "results": [
            {
                "key": "patch",
                "status": "applied",
                "diff": "--- a\n+++ b\n",
                "diagnostics": {"/w/probe.py": [PATCH_DIAGNOSTIC]},
            }
        ]
    })

    fragment = tool_call_message("fs", output)

    assert "<diff>--- a\n+++ b\n</diff>" in fragment
    assert (
        "/w/probe.py:2:5 error[unresolved-reference]: Name `missing_name` "
        "used when not defined"
    ) in fragment


def test_diagnostics_only_result_reports_its_diagnostics():
    output = json.dumps({
        "results": [
            {
                "key": "check",
                "status": "ok",
                "path": "probe.py",
                "diagnostics": [PATCH_DIAGNOSTIC],
            }
        ]
    })

    fragment = tool_call_message("fs", output)

    assert (
        '<span color="#606060">/w/probe.py:2:5 '
        "error[unresolved-reference]: Name `missing_name` used when not defined"
        "</span>" in fragment
    )


def test_diagnostic_notification_renders_in_dark_grey():
    output_text = json.dumps({
        "results": [
            {"key": "check", "status": "ok", "diagnostics": [PATCH_DIAGNOSTIC]}
        ]
    })
    output = io.StringIO()

    with redirect_stdout(output):
        display_xml(tool_call_message("fs", output_text), color=True)

    assert "38;2;96;96;96" in output.getvalue()


def test_diagnostic_without_a_range_reports_its_path_alone():
    entry = {**PATCH_DIAGNOSTIC, "range": None, "code": None}
    output = json.dumps({
        "results": [{"key": "check", "status": "ok", "diagnostics": [entry]}]
    })

    fragment = tool_call_message("fs", output)

    assert "/w/probe.py error: Name `missing_name`" in fragment


COLORED_OUTPUT = "\x1b[31mred\x1b[0m\nplain\n"


def test_command_output_replays_the_bytes_the_command_wrote(tmp_path, capsys):
    """Colors and cursor motion survive because the file holds bytes."""
    (tmp_path / "AAAAAAAA_output.log").write_text(COLORED_OUTPUT)
    fragment = command_output_reference(
        tmp_path / "AAAAAAAA_output.log", len(COLORED_OUTPUT.encode()), 200_000
    )

    display_xml(fragment, color=True, base_directory=tmp_path)

    assert capsys.readouterr().out == COLORED_OUTPUT


def test_command_output_replays_only_the_bytes_that_were_shown(
    tmp_path, capsys
):
    (tmp_path / "AAAAAAAA_output.log").write_text("123456789012345")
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


def test_replay_transcript_uses_current_rendering(tmp_path):
    transcript = tmp_path / "prefix.log"
    transcript.write_text("<response>**recent**</response>\n")
    output = io.StringIO()

    replay_transcript(transcript, color=True, stream=output)

    assert strip_ansi(output.getvalue()) == "recent\n"
    assert f"\x1b[0;1;{GREY}mrecent" in output.getvalue()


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
