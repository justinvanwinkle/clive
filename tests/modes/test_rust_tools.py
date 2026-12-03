import gzip
import hashlib

import pytest

from clive.modes.lsp import LspError
from clive.modes.rust_tools import _install_rust_analyzer
from clive.modes.rust_tools import RustAnalyzerEnvironment


def test_install_rust_analyzer_verifies_and_atomically_extracts_archive(
    tmp_path,
):
    executable = b"#!/bin/sh\nexit 0\n"
    archive = gzip.compress(executable)
    source = tmp_path / "rust-analyzer.gz"
    source.write_bytes(archive)
    target = tmp_path / "runtime" / "rust-analyzer"

    _install_rust_analyzer(
        source.as_uri(), hashlib.sha256(archive).hexdigest(), target, timeout=1
    )

    assert target.read_bytes() == executable
    assert target.stat().st_mode & 0o111


def test_install_rust_analyzer_rejects_wrong_checksum(tmp_path):
    archive = gzip.compress(b"executable")
    source = tmp_path / "rust-analyzer.gz"
    source.write_bytes(archive)

    with pytest.raises(LspError, match="checksum mismatch"):
        _install_rust_analyzer(
            source.as_uri(), "0" * 64, tmp_path / "rust-analyzer", timeout=1
        )


def test_unsupported_analyzer_version_fails_only_when_requested(
    tmp_path, capsys
):
    environment = RustAnalyzerEnvironment(
        tmp_path, "missing", install_timeout_seconds=1, lock_poll_seconds=0.01
    )

    with pytest.raises(LspError, match="rust-analyzer missing is unavailable"):
        environment.command()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Installing managed rust-analyzer" in captured.err
