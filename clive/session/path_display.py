import re
from pathlib import Path

from clive.constants import CLIVE_TOOLS_SIGIL
from clive.constants import SESSION_PATH_SIGIL


class PathDisplay:
    """Substitutes a sigil for a root that is long and never news.

    A result that names the managed ripgrep executable spends eighty
    characters restating where Clive installed it. The substitution is
    textual and one-way: it applies to what is shown and journaled, never
    to the tool output the conversation keeps, so a path the model reads
    back is still a path it can open.
    """

    def __init__(self, session_directory, tools_root):
        roots = (
            (str(Path(session_directory)), SESSION_PATH_SIGIL),
            (str(Path(tools_root)), CLIVE_TOOLS_SIGIL),
        )
        # Longest first, so a root nested inside another still wins.
        self._sigils = dict(roots)
        ordered = sorted(self._sigils, key=len, reverse=True)
        pattern = "|".join(re.escape(root) for root in ordered)
        self._root = re.compile(
            rf"""(?<![\w./-])(?:{pattern})(?=$|[/\s'"`,:;)\]}}])"""
        )

    def shorten(self, text):
        return self._root.sub(lambda match: self._sigils[match[0]], text)
