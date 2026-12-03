import unicodedata
from types import MappingProxyType

from clive.constants import EMOJI_MARKER
from clive.constants import EMOJI_NAME_CHARACTERS
from clive.constants import EMOJI_RANGES


def _build_names():
    names = {}
    for first, last in EMOJI_RANGES:
        for codepoint in range(first, last + 1):
            character = chr(codepoint)
            name = unicodedata.name(character, "")
            if not name:
                continue
            key = name.lower().replace(" ", "_").replace("-", "_")
            if not EMOJI_NAME_CHARACTERS.issuperset(key):
                continue
            names.setdefault(key, character)
    return MappingProxyType(dict(sorted(names.items())))


# Unicode character names are fixed by the standard, so this table is a
# derived constant rather than state: built once, never rebound, never
# mutated, and safe to share across sessions and threads. Sorting it here
# is what lets a lookup return matches in name order without sorting on
# every keystroke.
EMOJI_NAMES = _build_names()


def pending_name(characters, cursor):
    """Locate the `:name` ending at the cursor, if there is one.

    A colon only opens a name at the start of the line or after
    whitespace, so a time, a ratio, or a URL never starts completing.
    Returns the position of the colon and the name typed after it.
    """
    start = cursor
    while start and characters[start - 1] in EMOJI_NAME_CHARACTERS:
        start -= 1
    if start == cursor or not start:
        return None
    marker = start - 1
    if characters[marker] != EMOJI_MARKER:
        return None
    if not characters[start].isalpha():
        return None
    if marker and not characters[marker - 1].isspace():
        return None
    return marker, "".join(characters[start:cursor])


def matching_names(name, names):
    """Every name the typed text prefixes, in the table's order."""
    return tuple(
        (key, character)
        for key, character in names.items()
        if key.startswith(name)
    )
