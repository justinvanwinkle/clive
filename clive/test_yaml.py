# Tests and embedded fixtures from https://github.com/hackebrot/poyo 0.5.0.
# Copyright (c) 2015 Raphael Pierzina. MIT license; see clive/yaml.py.
# Upstream assertions consolidated into parametrized cases without filesystem
# fixtures or process-global logging configuration.

import pytest

from clive import yaml
from clive.yaml import parse_string

_SOURCES = {
    "foobar": """---
default_context: # foobar
    greeting: こんにちは
    email: "raphael@hackebrot.de"
    docs: true

    gui: FALSE
    123: 456.789
    # comment
    # allthethings
    'some:int': 1000000
    foo: "hallo #welt" #Inline comment :)
    longtext: >
        This is a multiline string.
        It can contain all manners of characters.

        Single line breaks are ignored,
        but blank linkes cause line breaks.
    trueish: Falseeeeeee
    blog   : raphael.codes
    relative-root: /          # web app root path (default: '')
    lektor: 0.0.0.0:5000      # local build
    doc_tools:
        # docs or didn't happen
        -    mkdocs
        - 'sphinx'

        - null
    # 今日は
zZz: True
NullValue: Null

# Block
# Comment

Hello World:
    # See you at EuroPython
    null: This is madness   # yo
    gh: https://github.com/{0}.git
"Yay #python": Cool!
""",
    "lists": """a:
  - 1
  - 2 # comment between a and b
b:
  - 3
  - 4
c:
  - 5
  - 6
# comment between c and d
d:
  - 7
  - 8
""",
    "multiline-string": """Hello World:
    multi: >
        This is a multiline string.
        It can contain all manners of characters.

        Single line breaks are ignored,
        but blank lines cause line breaks.
    withbreaks: |
        Here we will
        keep our linebreaks
    indent: >+6
        This has 2 leading spaces and 2 trailing new lines.


    chomped: >-
        Now trailing new line here.



""",
    "no-newline-list": """Hello World:
    # See you at EuroPython
    numbers:
        - 1
        - 2
    name: Toni Chu   # yo
    gh: https://github.com/{0}.git
    doc_tools:
        # docs or didn't happen
        -    mkdocs
        - 'sphinx'

        - null""",
    "no-newline": """Hello World:
    # See you at EuroPython
    name: Toni Chu   # yo
    gh: https://github.com/{0}.git
"Yay #python": 3.6""",
}


@pytest.fixture
def string_data(ymlfile):
    return _SOURCES[ymlfile]


@pytest.mark.parametrize("ymlfile", ["foobar"])
def test_parse_string(string_data):
    expected = {
        "default_context": {
            "greeting": "こんにちは",
            "email": "raphael@hackebrot.de",
            "docs": True,
            "gui": False,
            "lektor": "0.0.0.0:5000",
            "relative-root": "/",
            123: 456.789,
            "some:int": 1000000,
            "foo": "hallo #welt",
            "longtext": (
                "This is a multiline string. It can contain all "
                "manners of characters.\nSingle line breaks are "
                "ignored, but blank linkes cause line breaks.\n"
            ),
            "trueish": "Falseeeeeee",
            "blog": "raphael.codes",
            "doc_tools": ["mkdocs", "sphinx", None],
        },
        "zZz": True,
        "NullValue": None,
        "Hello World": {
            None: "This is madness",
            "gh": "https://github.com/{0}.git",
        },
        "Yay #python": "Cool!",
    }
    assert parse_string(string_data) == expected


@pytest.mark.parametrize("ymlfile", ["no-newline"])
def test_parse_string_no_newline(string_data):
    expected = {
        "Hello World": {"name": "Toni Chu", "gh": "https://github.com/{0}.git"},
        "Yay #python": 3.6,
    }
    assert parse_string(string_data) == expected


@pytest.mark.parametrize("ymlfile", ["no-newline-list"])
def test_parse_string_no_newline_list(string_data):
    expected = {
        "Hello World": {
            "numbers": [1, 2],
            "name": "Toni Chu",
            "gh": "https://github.com/{0}.git",
            "doc_tools": ["mkdocs", "sphinx", None],
        }
    }
    assert parse_string(string_data) == expected


@pytest.mark.parametrize("ymlfile", ["lists"])
def test_parse_string_lists(string_data):
    expected = {"a": [1, 2], "b": [3, 4], "c": [5, 6], "d": [7, 8]}
    assert parse_string(string_data) == expected


@pytest.mark.parametrize("ymlfile", ["multiline-string"])
def test_parse_multiline_string(string_data):
    expected = {
        "Hello World": {
            "multi": (
                "This is a multiline string. It can contain all manners "
                "of characters.\nSingle line breaks are ignored, but blank "
                "lines cause line breaks.\n"
            ),
            "withbreaks": "Here we will\nkeep our linebreaks\n",
            "indent": (
                "  This has 2 leading spaces and 2 trailing new lines.\n\n"
            ),
            "chomped": "Now trailing new line here.",
        }
    }
    assert parse_string(string_data) == expected


@pytest.mark.parametrize(
    ("pattern", "source", "expected"),
    [
        (yaml.COMMENT, "# baz\n - bar\nfoobar", "# baz\n"),
        (yaml.COMMENT, "    # baz\n - bar\nfoobar", "    # baz\n"),
        (yaml.BLANK_LINE, "  \nfoobar", "  \n"),
        (yaml.DASHES, "---\nfoobar", "---\n"),
    ],
)
def test_ignored_patterns(pattern, source, expected):
    match = pattern.match(source)
    assert match is not None
    assert match.group() == expected


@pytest.mark.parametrize(
    "items",
    ['  - foo\n - "bar"\n    - 123\n', '  - foo\n\n    - "bar"\n    - 123\n'],
)
def test_list_pattern(items):
    source = f"hmm:\n{items}-bing"
    match = yaml.LIST.match(source)
    assert match is not None
    assert match.group() == source.removesuffix("-bing")
    groups = match.groupdict()
    assert groups["indent"] == ""
    assert groups["items"] == items
    assert groups["variable"] == "hmm"


@pytest.mark.parametrize("blank", ["", "\n"])
def test_list_item_pattern(blank):
    found = yaml.LIST_ITEM.findall(f" - foo # baz\n{blank} - bar\nfoobar")
    assert found is not None
    assert found == ["foo", "bar"]


def test_simple_pattern():
    match = yaml.SIMPLE.match("   foo: bar # baz\n - bar\nfoobar")
    assert match is not None
    assert match.group() == "   foo: bar # baz\n"
    groups = match.groupdict()
    assert groups["indent"] == "   "
    assert groups["variable"] == "foo"
    assert groups["value"] == "bar"


def test_section_pattern():
    match = yaml.SECTION.match("   foo: # baz\n      - bar\nfoobar")
    assert match is not None
    assert match.group() == "   foo: # baz\n"
    groups = match.groupdict()
    assert groups["indent"] == "   "
    assert groups["variable"] == "foo"


@pytest.mark.parametrize(
    ("pattern", "values"),
    [
        (yaml.NULL, ("null", "Null", "NULL", "~")),
        (yaml.TRUE, ("true", "True", "TRUE")),
        (yaml.FALSE, ("false", "False", "FALSE")),
        (yaml.FLOAT, ("1.0", "42.820308", "39.2234e9")),
        (yaml.INT, ("1", "42", "3922349")),
    ],
)
def test_scalar_patterns(pattern, values):
    for value in values:
        match = pattern.match(value)
        assert match is not None
        assert match.group() == value


@pytest.mark.parametrize(
    ("source", "expected", "quotes"),
    [
        ("foo bar baz ", "foo bar baz ", ""),
        ("'foo bar baz'   ", "'foo bar baz'", "'"),
        ('"foo bar baz" ', '"foo bar baz"', '"'),
    ],
)
def test_string_pattern(source, expected, quotes):
    match = yaml.STR.match(source)
    assert match is not None
    assert match.group() == expected
    assert match.groupdict()["quotes"] == quotes
