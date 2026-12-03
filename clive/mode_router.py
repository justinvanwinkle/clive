import logging

log = logging.getLogger(__name__)


class ModeError(RuntimeError):
    """A mode failure that may degrade diagnostics without losing edits."""


class ModeRouter:
    """Fan file-change notifications and diagnostics out to language modes."""

    def __init__(self, modes=()):
        self._modes = tuple(modes)

    def notify_changes(self, event, *, cancel):
        log.debug(
            "notifying modes count=%d changes=%d",
            len(self._modes),
            len(event.get("changes", ())),
        )
        diagnostics = {}
        errors = []
        for mode in self._modes:
            try:
                mode_diagnostics = mode.notify_changes(event, cancel=cancel)
            except ModeError as error:
                log.exception(
                    "mode change notification failed type=%s",
                    type(mode).__name__,
                )
                errors.append(error)
                continue
            if mode_diagnostics:
                diagnostics.update(mode_diagnostics)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            message = "; ".join(str(error) for error in errors)
            raise ModeError(message)
        log.debug("mode notifications finished files=%d", len(diagnostics))
        return diagnostics

    def diagnostics(self, path, *, cancel):
        for mode in self._modes:
            diagnostics = mode.diagnostics(path, cancel=cancel)
            if diagnostics is not None:
                log.debug(
                    "diagnostics provided path=%s mode=%s count=%d",
                    path,
                    type(mode).__name__,
                    len(diagnostics),
                )
                return diagnostics
        log.debug("diagnostics unsupported path=%s", path)
        return None
