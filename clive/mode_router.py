class ModeError(RuntimeError):
    """A mode failure that may degrade diagnostics without losing edits."""


class ModeRouter:
    def __init__(self, base_text):
        self._base_text = base_text
        self._modes = []

    def register(self, mode):
        self._modes.append(mode)

    def read(self, key, path):
        return self._base_text.read(key, path)

    def patch(self, key, document, changes):
        return self._base_text.patch(key, document, changes)

    def undo(self, key, of, changes):
        return self._base_text.undo(key, of, changes)

    def resolve(self, path):
        return self._base_text.resolve(path)

    def notify_changes(self, event):
        diagnostics = {}
        errors = []
        for mode in self._modes:
            try:
                mode_diagnostics = mode.notify_changes(event)
            except ModeError as error:
                errors.append(error)
                continue
            if mode_diagnostics:
                diagnostics.update(mode_diagnostics)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            message = "; ".join(str(error) for error in errors)
            raise ModeError(message)
        return diagnostics

    def diagnostics(self, path):
        for mode in self._modes:
            diagnostics = mode.diagnostics(path)
            if diagnostics is not None:
                return diagnostics
        return None
