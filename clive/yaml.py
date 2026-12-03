# Vendored from https://github.com/hackebrot/poyo, version 0.5.0.
# PyPI source SHA-256:
# e26956aa780c45f011ca9886f044590e2d8fd8b61db7b1c1cf4e0869f48ed4dd
# Amalgamated nodes, exceptions, patterns, and parser; _Parser renamed Parser.
# Upstream debug logging wrappers and unused file-reading helper omitted.
#
# The MIT License (MIT)
# Copyright (c) 2015 Raphael Pierzina
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

import re


class PoyoException(Exception):
    pass


class NoMatchException(PoyoException):
    pass


class NoParentException(PoyoException):
    pass


class NoTypeException(PoyoException):
    pass


class IgnoredMatchException(PoyoException):
    pass


# The upstream mixin hierarchy is collapsed into one container type.
class Container:
    def __init__(self, level):
        self.level = level
        self.children = []

    def __call__(self):
        return {child.name: child() for child in self.children}


def _attach(child, parent):
    # A key indented under a scalar finds that scalar as its parent.
    if not isinstance(parent, Container):
        message = "Parent of ChildMixin instance needs to be a Container."
        raise ValueError(message)
    parent.children.append(child)


class Section(Container):
    def __init__(self, name, level, *, parent):
        super().__init__(level)
        self.name = name
        _attach(self, parent)

    def __repr__(self):
        return f"<Section name: {self.name}>"


class Simple:
    def __init__(self, name, level, value, *, parent):
        self.name = name
        self.level = level
        self.value = value
        _attach(self, parent)

    def __call__(self):
        return self.value

    def __repr__(self):
        return f"<Simple name: {self.name}, value: {self.value}>"


_INDENT = r"(?P<indent>^ *)"
_INDENT_MATCH = r"(?P=indent)"
_VAR = r"(?P<variable>.+?)\s*:"
_VALUE = r"(?P<value>(?:(?P<q2>['\"]).*?(?P=q2))|[^#]+?)"
_STR_VALUE = r"((?:(?P<q2>['\"]).*?(?P=q2))|[^#]+?)"
_NEWLINE = r"$\n"
_OPT_NEWLINE = r"$\n?"
_BLANK = r" +"
_INLINE_COMMENT = r"(?: +#.*)?"
_COMMENT = r"^ *#.*" + _NEWLINE
_BLANK_LINE = r"^[ \t]*" + _NEWLINE
_DASHES = r"^---" + _NEWLINE
_SECTION = _INDENT + _VAR + _INLINE_COMMENT + _NEWLINE
_SIMPLE = _INDENT + _VAR + _BLANK + _VALUE + _INLINE_COMMENT + _OPT_NEWLINE
_MULTILINE = (
    _INDENT
    + _VAR
    + _BLANK
    + r"(?P<blockstyle>[>|])(?P<chomping>[+-]?)(?P<forceindent>\d*) *"
    + _INLINE_COMMENT
    + _NEWLINE
)
_MULTILINE_STR = (
    _INDENT_MATCH + _BLANK + _STR_VALUE + _NEWLINE + r"|" + _BLANK_LINE
)
_MULTILINE_SECTION = (
    _MULTILINE + r"(?P<lines>(?:" + _MULTILINE_STR + r")*" + r")"
)
_LIST_VALUE = (
    _BLANK
    + r"-"
    + _BLANK
    + r"('.*?'|\".*?\"|[^#\n]+?)"
    + _INLINE_COMMENT
    + _OPT_NEWLINE
)
_LIST_ITEM = _BLANK_LINE + r"|" + _COMMENT + r"|" + _LIST_VALUE
_LIST = _SECTION + r"(?P<items>(?:" + _LIST_ITEM + r")*" + _LIST_VALUE + r")"
_NULL = r"\b(null|Null|NULL)\b|~"
_TRUE = r"\b(true|True|TRUE)\b"
_FALSE = r"\b(false|False|FALSE)\b"
_INT = r"[-+]?[0-9]+"
_FLOAT = r"([-+]?(\.[0-9]+|[0-9]+(\.[0-9]*)?)([eE][-+]?[0-9]+)?)"
_STR = r"(?P<quotes>['\"]?).*(?P=quotes)"

COMMENT = re.compile(_COMMENT, re.MULTILINE)
BLANK_LINE = re.compile(_BLANK_LINE, re.MULTILINE)
DASHES = re.compile(_DASHES, re.MULTILINE)
LIST = re.compile(_LIST, re.MULTILINE)
SIMPLE = re.compile(_SIMPLE, re.MULTILINE)
SECTION = re.compile(_SECTION, re.MULTILINE)
LIST_ITEM = re.compile(_LIST_VALUE, re.MULTILINE)
NULL = re.compile(_NULL)
TRUE = re.compile(_TRUE)
FALSE = re.compile(_FALSE)
FLOAT = re.compile(_FLOAT)
INT = re.compile(_INT)
STR = re.compile(_STR)
MULTILINE_STR = re.compile(_MULTILINE_SECTION, re.MULTILINE)


class Parser:
    def __init__(self, source):
        self.pos = 0
        self.source = source
        self.max_pos = len(self.source)
        self.root = Container(-1)
        self.seen = [self.root]
        self.rules = (
            (COMMENT, self.parse_ignored),
            (BLANK_LINE, self.parse_ignored),
            (DASHES, self.parse_ignored),
            (LIST, self.parse_list),
            (MULTILINE_STR, self.parse_multiline_str),
            (SIMPLE, self.parse_simple),
            (SECTION, self.parse_section),
        )
        self.tag_rules = (
            (NULL, self.parse_null),
            (TRUE, self.parse_true),
            (FALSE, self.parse_false),
            (INT, self.parse_int),
            (FLOAT, self.parse_float),
            (STR, self.parse_str),
        )

    def find_at_level(self, level):
        for candidate in reversed(self.seen):
            if candidate.level < level:
                return candidate
        message = f"Unable to find element at level {level}"
        raise NoParentException(message)

    def read_from_tag(self, string):
        for pattern, callback in self.tag_rules:
            match = pattern.match(string)
            if not match or match.group() != string:
                continue
            return callback(match)
        message = f'Unable to determine type for "{string}"'
        raise NoTypeException(message)

    def parse_ignored(self, match):
        raise IgnoredMatchException

    def parse_list(self, match):
        groups = match.groupdict()
        level = len(groups["indent"])
        parent = self.find_at_level(level)
        item_matches = LIST_ITEM.findall(groups["items"])
        list_items = [self.read_from_tag(value) for value in item_matches]
        variable = self.read_from_tag(groups["variable"])
        return Simple(variable, level, list_items, parent=parent)

    def parse_simple(self, match):
        groups = match.groupdict()
        level = len(groups["indent"])
        parent = self.find_at_level(level)
        variable = self.read_from_tag(groups["variable"])
        value = self.read_from_tag(groups["value"])
        return Simple(variable, level, value, parent=parent)

    def parse_section(self, match):
        groups = match.groupdict()
        level = len(groups["indent"])
        parent = self.find_at_level(level)
        return Section(
            self.read_from_tag(groups["variable"]), level, parent=parent
        )

    def parse_null(self, match):
        return None

    def parse_true(self, match):
        return True

    def parse_false(self, match):
        return False

    def parse_int(self, match):
        return int(match.group())

    def parse_float(self, match):
        return float(match.group())

    def parse_str(self, match):
        quotes = match.group("quotes")
        return match.group().strip(quotes)

    def join_lines(self, lines, *, keep_newlines=False):
        result = ""
        concat = "\n" if keep_newlines else " "
        for line in lines:
            if line:
                result += line + concat
            else:
                result += "\n"
        return result.rstrip(" ").replace(" \n", "\n")

    def parse_multiline_str(self, match):
        groups = match.groupdict()
        keep_newlines = groups["blockstyle"] == "|"
        chomp = groups["chomping"]
        level = len(groups["indent"])
        parent = self.find_at_level(level)
        variable = self.read_from_tag(groups["variable"])
        lines = groups["lines"].splitlines()
        if not lines:
            return Simple(variable, level, "", parent=parent)
        first_indent = groups["forceindent"]
        if first_indent:
            first_indent = int(first_indent)
        else:
            first_indent = len(lines[0]) - len(lines[0].lstrip())
        value = self.join_lines(
            [line[first_indent:] for line in lines], keep_newlines=keep_newlines
        )
        if not chomp:
            value = value.rstrip("\n") + "\n"
        elif chomp == "-":
            value = value.rstrip("\n")
        return Simple(variable, level, value, parent=parent)

    def find_match(self):
        for pattern, callback in self.rules:
            match = pattern.match(self.source, pos=self.pos)
            if not match:
                continue
            try:
                node = callback(match)
            except IgnoredMatchException:
                pass
            else:
                self.seen.append(node)
            return match
        message = (
            f"None of the known patterns match for {self.source[self.pos :]}"
        )
        raise NoMatchException(message)

    def __call__(self):
        while self.pos < self.max_pos:
            match = self.find_match()
            self.pos = match.end()
        return self.root()


def parse_string(string):
    return Parser(string)()
