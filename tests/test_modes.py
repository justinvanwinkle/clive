import pytest

from clive.modes import FileIdentifier
from clive.modes import ModeRegistry


class FakeModeServer:
    def __init__(self, name, file_types):
        self.name = name
        self.file_types = frozenset(file_types)

    def read_file(self, path):
        return {"path": str(path)}

    def apply_patch(self, key, sections):
        return {"key": key, "sections": sections}

    def undo(self, key):
        return {"key": key}

    def notify_changes(self, changes):
        self.changes = changes


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("main.py", "python"),
        ("types.pyi", "python"),
        ("client.js", "javascript"),
        ("component.jsx", "javascript"),
        ("client.ts", "typescript"),
        ("component.tsx", "typescript"),
        ("lib.rs", "rust"),
        ("main.go", "go"),
        ("document.xml", "xml"),
        ("data.json", "json"),
        ("config.toml", "toml"),
    ],
)
def test_file_identifier_uses_extension(tmp_path, filename, expected):
    path = tmp_path / filename
    path.write_text("#!/usr/bin/env python\n")

    assert FileIdentifier().identify(path) == expected


@pytest.mark.parametrize(
    ("shebang", "expected"),
    [
        ("#!/usr/bin/python3", "python"),
        ("#!/usr/bin/env python", "python"),
        ("#!/usr/bin/env -S python3 -I", "python"),
        ("#!/usr/bin/node", "javascript"),
        ("#!/usr/bin/env node", "javascript"),
        ("#!/usr/bin/env deno", "javascript"),
    ],
)
def test_file_identifier_uses_shebang_without_known_extension(
    tmp_path, shebang, expected
):
    path = tmp_path / "command"
    path.write_text(f"{shebang}\n")

    assert FileIdentifier().identify(path) == expected


def test_file_identifier_falls_back_to_text_or_binary(tmp_path):
    text = tmp_path / "README"
    binary = tmp_path / "image"
    missing = tmp_path / "new-file"
    text.write_text("plain text\n")
    binary.write_bytes(b"\xff\xfe\x00")

    identifier = FileIdentifier()

    assert identifier.identify(text) == "text"
    assert identifier.identify(binary) == "binary"
    assert identifier.identify(missing) == "text"


def test_registry_selects_node_deterministically():
    fallback = FakeModeServer("plain-text", {"text", "binary"})
    registry = ModeRegistry(fallback)
    registry.register(FakeModeServer("zeta-python", {"python"}))
    registry.register(FakeModeServer("alpha-python", {"python"}))

    assert registry.select("python").name == "alpha-python"


def test_registry_uses_configured_node():
    fallback = FakeModeServer("plain-text", {"text", "binary"})
    registry = ModeRegistry(fallback, preferred_modes={"python": "zeta-python"})
    registry.register(FakeModeServer("alpha-python", {"python"}))
    registry.register(FakeModeServer("zeta-python", {"python"}))

    assert registry.select("python").name == "zeta-python"


def test_registry_falls_back_when_no_node_understands_type():
    fallback = FakeModeServer("plain-text", {"text", "binary"})
    registry = ModeRegistry(fallback)

    assert registry.select("rust") is fallback


def test_registry_rejects_invalid_configured_node():
    fallback = FakeModeServer("plain-text", {"text", "binary"})
    registry = ModeRegistry(fallback, preferred_modes={"python": "json-mode"})
    registry.register(FakeModeServer("json-mode", {"json"}))

    with pytest.raises(ValueError, match="does not understand 'python'"):
        registry.select("python")


def test_registry_rejects_duplicate_node_names():
    fallback = FakeModeServer("plain-text", {"text", "binary"})
    registry = ModeRegistry(fallback)
    registry.register(FakeModeServer("python", {"python"}))

    with pytest.raises(ValueError, match="already registered"):
        registry.register(FakeModeServer("python", {"python"}))
