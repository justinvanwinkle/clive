import fcntl
import hashlib
import io
import time
import zipfile
from pathlib import Path

import pytest

from clive.modes.lsp import LspError
from clive.modes.managed import acquire_lock
from clive.modes.typescript_tools import _install_bun
from clive.modes.typescript_tools import _install_typescript_tools
from clive.modes.typescript_tools import typescript_cache_root
from clive.modes.typescript_tools import TypeScriptToolEnvironment


def bun_archive():
    content = b"#!/bin/sh\nexit 0\n"
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("bun-linux-x64/bun", content)
    return output.getvalue(), content


def test_install_bun_verifies_and_atomically_extracts_archive(tmp_path):
    archive, executable = bun_archive()
    source = tmp_path / "source.zip"
    source.write_bytes(archive)
    target = tmp_path / "runtime" / "bun"

    _install_bun(
        source.as_uri(), hashlib.sha256(archive).hexdigest(), target, timeout=1
    )

    assert target.read_bytes() == executable
    assert target.stat().st_mode & 0o111


def test_install_bun_rejects_wrong_checksum(tmp_path):
    archive, _ = bun_archive()
    source = tmp_path / "source.zip"
    source.write_bytes(archive)

    with pytest.raises(LspError, match="checksum mismatch"):
        _install_bun(source.as_uri(), "0" * 64, tmp_path / "bun", timeout=1)


def test_install_typescript_tools_uses_frozen_scriptless_install(tmp_path):
    arguments_path = tmp_path / "arguments.txt"
    bun = tmp_path / "bun"
    bun.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{arguments_path}"\n'
        "mkdir -p node_modules/typescript/lib\n"
        "mkdir -p node_modules/typescript-language-server/lib\n"
        "touch node_modules/typescript/lib/tsserver.js\n"
        "touch node_modules/typescript-language-server/lib/cli.mjs\n"
    )
    bun.chmod(0o755)
    target = tmp_path / "tools"

    _install_typescript_tools(bun, target, timeout=1)

    assert arguments_path.read_text().splitlines() == [
        "install",
        "--frozen-lockfile",
        "--ignore-scripts",
    ]
    assert (target / "node_modules/typescript/lib/tsserver.js").is_file()
    assert (
        target / "node_modules/typescript-language-server/lib/cli.mjs"
    ).is_file()


def test_install_lock_times_out_when_another_owner_holds_it(tmp_path):
    lock_path = tmp_path / "install.lock"
    with lock_path.open("a+b") as owner, lock_path.open("a+b") as waiter:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)

        with pytest.raises(LspError, match="timed out waiting"):
            acquire_lock(waiter, time.monotonic(), "TypeScript tooling")


def test_typescript_cache_root_requires_absolute_xdg_path(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert typescript_cache_root() == tmp_path

    monkeypatch.setenv("XDG_CACHE_HOME", "relative")
    assert typescript_cache_root() == Path.home() / ".cache"


def test_unsupported_bun_version_fails_only_when_tooling_is_requested(tmp_path):
    environment = TypeScriptToolEnvironment(
        tmp_path, "missing", install_timeout_seconds=1
    )

    with pytest.raises(LspError, match="Bun missing is unavailable"):
        environment.command()
