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


def test_mode_router_combines_base_text_with_selected_language_mode():
    router = ModeRouter(RecordingBaseText())
    router.register(TextMode())
    router.register(PythonMode())

    assert router.read("read", "example.py") == ("read", "example.py")
    assert router.diagnostics("example.py") == ["example.py"]
