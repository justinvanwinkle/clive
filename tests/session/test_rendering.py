import re

import pytest

from clive.session.rendering import MarkdownStyler

GREY = "38;2;160;160;160"


def strip_ansi(text):
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def render(chunks, style=GREY):
    styler = MarkdownStyler()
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


@pytest.mark.parametrize(
    "text",
    [
        "* bullet line\n",
        "2 * 3 = 6\n",
        "a ** b\n",
        "ls *.py\n",
        "#!/usr/bin/env zsh\n",
        "#nospace\n",
        "`` \n",
    ],
)
def test_non_markdown_marker_uses_pass_through_unstyled(text):
    output = render([text])
    assert strip_ansi(output) == text
    plain_prefix = f"\x1b[0;{GREY}m"
    styles = set(re.findall(r"\x1b\[[0-9;]*m", output))
    assert styles == {plain_prefix}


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


def test_unclosed_fence_styles_rest_as_code():
    output = render(["```\ncode line\n", "more\n"])
    assert strip_ansi(output) == "code line\nmore\n"
    assert "\x1b[0;38;2;209;154;102mcode line\n" in output


def test_none_base_style_resets_instead_of_coloring():
    output = render(["plain **bold**"], style=None)
    assert strip_ansi(output) == "plain bold"
    assert "\x1b[0mplain " in output
    assert "\x1b[0;1mbold" in output
