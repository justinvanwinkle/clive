import json
import sys
from pathlib import Path

import pytest

from clive.modes.typescript import TypeScriptMode

FAKE_SERVER = Path(__file__).parent / "fake_lsp_server.py"


def make_mode(tmp_path):
    tsserver_path = (
        tmp_path / "node_modules" / "typescript" / "lib" / "tsserver.js"
    )
    tsserver_path.parent.mkdir(parents=True, exist_ok=True)
    tsserver_path.touch()
    journal_path = tmp_path / "journal.jsonl"
    command = [sys.executable, str(FAKE_SERVER), str(journal_path), "push", "1"]
    mode = TypeScriptMode(
        tmp_path,
        command,
        bun_version="test",
        install_timeout_seconds=1,
        request_timeout_seconds=1,
    )
    return mode, journal_path


@pytest.mark.parametrize(
    ("filename", "language_id"),
    [
        ("file.ts", "typescript"),
        ("file.tsx", "typescriptreact"),
        ("file.js", "javascript"),
        ("file.jsx", "javascriptreact"),
        ("file.mjs", "javascript"),
        ("file.cjs", "javascript"),
        ("file.mts", "typescript"),
        ("file.cts", "typescript"),
    ],
)
def test_typescript_mode_opens_supported_files_with_language_id(
    tmp_path, filename, language_id
):
    path = tmp_path / filename
    path.write_text("const value = 1;\n")
    mode, journal_path = make_mode(tmp_path)

    with mode:
        diagnostics = mode.diagnostics(path)

    journal = [
        json.loads(line) for line in journal_path.read_text().splitlines()
    ]
    did_open = next(
        item for item in journal if item.get("method") == "textDocument/didOpen"
    )
    assert did_open["params"]["textDocument"]["languageId"] == language_id
    initialize = next(
        item for item in journal if item.get("method") == "initialize"
    )
    tsserver_path = (
        tmp_path / "node_modules" / "typescript" / "lib" / "tsserver.js"
    )
    assert initialize["params"]["initializationOptions"] == {
        "tsserver": {"path": str(tsserver_path.resolve())}
    }
    assert diagnostics[0]["path"] == filename
    assert not any(
        item.get("method") == "textDocument/diagnostic" for item in journal
    )


def test_typescript_mode_ignores_unsupported_files(tmp_path):
    path = tmp_path / "file.py"
    path.write_text("value = 1\n")
    mode, journal_path = make_mode(tmp_path)

    with mode:
        diagnostics = mode.diagnostics(path)

    assert diagnostics is None
    assert not journal_path.exists()


def test_typescript_mode_waits_for_fresh_diagnostics_after_change(tmp_path):
    path = tmp_path / "file.ts"
    path.write_text("const value = 1;\n")
    mode, journal_path = make_mode(tmp_path)
    event = {"changes": [{"path": str(path), "kind": "modified"}]}

    with mode:
        mode.notify_changes(event)
        path.write_text("const value = 2;\n")
        diagnostics = mode.notify_changes(event)

    journal = [
        json.loads(line) for line in journal_path.read_text().splitlines()
    ]
    changes = [
        item
        for item in journal
        if item.get("method") == "textDocument/didChange"
    ]
    assert diagnostics[str(path.resolve())][0]["path"] == "file.ts"
    assert changes[-1]["params"]["contentChanges"] == [
        {"text": "const value = 2;\n"}
    ]
