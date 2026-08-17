import pytest

from clive.mode_router import ModeError
from clive.mode_router import ModeRouter


class RecordingBaseText:
    def read(self, key, path):
        return key, path


class TextMode:
    def diagnostics(self, path):
        return None


class PythonMode:
    def diagnostics(self, path):
        return [str(path)]


class FailingMode:
    def notify_changes(self, event):
        message = "language server failed"
        raise ModeError(message)


class RecordingMode:
    def __init__(self):
        self.events = []

    def notify_changes(self, event):
        self.events.append(event)
        return {}


def test_mode_router_combines_base_text_with_selected_language_mode():
    router = ModeRouter(RecordingBaseText())
    router.register(TextMode())
    router.register(PythonMode())

    assert router.read("read", "example.py") == ("read", "example.py")
    assert router.diagnostics("example.py") == ["example.py"]


def test_mode_failure_does_not_prevent_later_change_notifications():
    router = ModeRouter(RecordingBaseText())
    recording = RecordingMode()
    event = {"changes": [{"path": "file.ts", "kind": "modified"}]}
    router.register(FailingMode())
    router.register(recording)

    with pytest.raises(ModeError, match="language server failed"):
        router.notify_changes(event)

    assert recording.events == [event]
