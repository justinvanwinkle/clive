from typing import NamedTuple


class DocumentSnapshot(NamedTuple):
    version: int
    text: str


class DocumentPosition(NamedTuple):
    line: int
    character: int

    def to_lsp(self):
        return {"line": self.line, "character": self.character}


def read_position(value):
    """Read a zero-based LSP Position from server output."""
    line = value["line"]
    character = value["character"]
    if line < 0 or character < 0:
        message = "LSP position coordinates must be nonnegative"
        raise ValueError(message)
    return DocumentPosition(line, character)


def code_units(text, encoding):
    """Length of text in the units of an LSP position encoding."""
    if encoding == "utf-8":
        return len(text.encode("utf-8"))
    if encoding == "utf-16":
        return len(text.encode("utf-16-le")) // 2
    if encoding == "utf-32":
        return len(text)
    message = f"unrecognized server position encoding: {encoding}"
    raise ValueError(message)


def supports_capability(capabilities, capability):
    if not capability:
        return True
    value = capabilities
    for key in capability.split("."):
        if not isinstance(value, dict):
            return False
        value = value.get(key)
    if key in {
        "resolveProvider",
        "prepareProvider",
        "delta",
        "workspaceDiagnostics",
    }:
        return value is True
    return value is True or isinstance(value, dict)
