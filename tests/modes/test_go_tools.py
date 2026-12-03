import tarfile
from pathlib import Path

from clive.modes.go_tools import _build_gopls
from clive.modes.go_tools import GoToolEnvironment

_GO_SCRIPT = """#!/bin/sh
printf '%s\\n' "$@" > "{arguments}"
printf '#!/bin/sh\\nexit 0\\n' > "$GOBIN/gopls"
"""


def fake_go(tmp_path):
    arguments = tmp_path / "arguments.txt"
    executable = tmp_path / "go" / "bin" / "go"
    executable.parent.mkdir(parents=True)
    executable.write_text(_GO_SCRIPT.format(arguments=arguments))
    executable.chmod(0o755)
    return executable, arguments


def test_build_gopls_stages_pinned_executable(tmp_path):
    staging = tmp_path / "environment"
    _, arguments = fake_go(staging)
    target = staging / "gopls"

    _build_gopls(
        staging, "0.23.0", timeout=1, progress_seconds=5, termination_timeout=5
    )

    assert arguments.read_text().splitlines() == [
        "install",
        "golang.org/x/tools/gopls@v0.23.0",
    ]
    assert target.is_file()
    assert target.stat().st_mode & 0o111


def test_managed_go_toolchain_installs_gopls_and_supplies_runtime_environment(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("PATH", "")

    def download_go(_url, _digest, target, _timeout, _label):
        go, _arguments = fake_go(tmp_path)
        with tarfile.open(target, "w:gz") as archive:
            archive.add(go, arcname="go/bin/go")

    monkeypatch.setattr("clive.modes.go_tools.download_verified", download_go)
    environment = GoToolEnvironment(
        tmp_path,
        "1.26.6",
        "0.23.0",
        install_timeout_seconds=1,
        build_progress_seconds=5,
        termination_timeout_seconds=5,
        lock_poll_seconds=0.01,
    )

    command = environment.command()
    process_environment = environment.process_environment()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Installing managed Go tooling" in captured.err

    assert Path(command[0]).is_file()
    assert Path(process_environment["GOROOT"]).name == "go"
    assert Path(process_environment["GOROOT"]).parent.name.startswith(
        "go-1.26.6-gopls-0.23.0-"
    )
    assert process_environment["GOTOOLCHAIN"] == "local"
    assert process_environment["PATH"].startswith(
        f"{process_environment['GOROOT']}/bin"
    )
