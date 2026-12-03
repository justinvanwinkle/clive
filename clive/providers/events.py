class ContentEvents:
    """Keep raw content boundaries independent of transcript formatting."""

    def __init__(self):
        self._active = False

    def text(self, delta):
        return self._delta("text", delta)

    def reasoning(self, delta):
        return self._delta("reasoning", delta)

    def _delta(self, kind, delta):
        if not delta:
            return None
        self._active = True
        return {"type": kind, "text": delta}

    def close(self):
        if not self._active:
            return None
        self._active = False
        return {"type": "content_end"}

    def enclose(self, events):
        try:
            completed = yield from events
        except GeneratorExit:
            raise
        except BaseException:
            if closing := self.close():
                yield closing
            raise
        if closing := self.close():
            yield closing
        return completed
