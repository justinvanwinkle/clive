import pytest

from clive.mode_router import ModeError
from clive.mode_router import ModeRouter
from clive.providers.http import Cancellation


class TextMode:
    def diagnostics(self, path, *, cancel):
        return None


class PythonMode:
    def __init__(self, token):
        self.token = token

    def diagnostics(self, path, *, cancel):
        assert cancel is self.token
        return [str(path)]


class FailingMode:
    def notify_changes(self, event, *, cancel=None):
        message = "language server failed"
        raise ModeError(message)


class RecordingMode:
    def __init__(self):
        self.events = []

    def notify_changes(self, event, *, cancel=None):
        self.events.append(event)
        return {}


def test_mode_router_uses_the_first_mode_that_provides_diagnostics():
    token = Cancellation()
    router = ModeRouter((TextMode(), PythonMode(token)))

    assert router.diagnostics("example.py", cancel=token) == ["example.py"]


def test_mode_failure_does_not_prevent_later_change_notifications():
    recording = RecordingMode()
    router = ModeRouter((FailingMode(), recording))
    event = {"changes": [{"path": "file.ts", "kind": "modified"}]}

    with pytest.raises(ModeError, match="language server failed"):
        router.notify_changes(event, cancel=Cancellation())

    assert recording.events == [event]
