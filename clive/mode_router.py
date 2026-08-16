class ModeError(RuntimeError):
    """A mode failure that may degrade diagnostics without losing edits."""


class ModeRouter:
    def __init__(self):
        self._modes = []

    def register(self, mode):
        self._modes.append(mode)

    def notify_changes(self, event):
        diagnostics = {}
        for mode in self._modes:
            mode_diagnostics = mode.notify_changes(event)
            if mode_diagnostics:
                diagnostics.update(mode_diagnostics)
        return diagnostics

    def diagnostics(self, path):
        for mode in self._modes:
            diagnostics = mode.diagnostics(path)
            if diagnostics is not None:
                return diagnostics
        return None
