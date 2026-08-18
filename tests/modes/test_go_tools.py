from pathlib import Path

import pytest

from clive.modes.go_tools import _install_gopls
from clive.modes.go_tools import go_cache_root
from clive.modes.go_tools import GoToolEnvironment
from clive.modes.lsp import LspError


def fake_go(tmp_path):
    arguments = tmp_path / "arguments.txt"
    executable = tmp_path / "go"
    executable.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{arguments}"\n'
        'printf "#!/bin/sh\\nexit 0\\n" > "$GOBIN/gopls"\n'
        'chmod +x "$GOBIN/gopls"\n'
    )
    executable.chmod(0o755)
    return executable, arguments


def test_install_gopls_builds_pinned_module_and_atomically_publishes(tmp_path):
    go, arguments = fake_go(tmp_path)
    target = tmp_path / "runtime" / "gopls"

    _install_gopls(
        go,
        target,
        "0.23.0",
        timeout=1,
        progress_seconds=5,
        termination_timeout=5,
    )

    assert arguments.read_text().splitlines() == [
        "install",
        "golang.org/x/tools/gopls@v0.23.0",
    ]
    assert target.is_file()
    assert target.stat().st_mode & 0o111


def test_go_cache_root_requires_absolute_xdg_path(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert go_cache_root() == tmp_path

    monkeypatch.setenv("XDG_CACHE_HOME", "relative")
    assert go_cache_root() == Path.home() / ".cache"


def test_missing_go_toolchain_fails_only_when_gopls_is_requested(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("PATH", "")
    environment = GoToolEnvironment(
        tmp_path,
        "0.23.0",
        install_timeout_seconds=1,
        build_progress_seconds=5,
        termination_timeout_seconds=5,
    )

    with pytest.raises(LspError, match="Go toolchain is required"):
        environment.command()
