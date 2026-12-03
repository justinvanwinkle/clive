from typing import NamedTuple


class ReadBaseline(NamedTuple):
    content: str
    digest: str


class ReadContext:
    def __init__(self, groups=()):
        self._baselines = {}
        self._updates = []
        for group in groups:
            for entry in group:
                self._apply(entry)

    def lookup(self, path, view):
        return self._baselines.get((str(path), view))

    def record(self, path, view, content, digest, before_digest=None):
        entry = {
            "path": str(path),
            "view": view,
            "content": content,
            "digest": digest,
            "before_digest": before_digest,
        }
        self._updates.append(entry)
        self._apply(entry)

    @property
    def updates(self):
        return tuple(dict(entry) for entry in self._updates)

    def _apply(self, entry):
        key = entry["path"], entry["view"]
        before_digest = entry["before_digest"]
        if before_digest is not None:
            previous = self._baselines.get(key)
            if previous is None or previous.digest != before_digest:
                return
        self._baselines[key] = ReadBaseline(entry["content"], entry["digest"])
