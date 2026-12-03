import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _executable(path, content):
    path.write_text(content)
    path.chmod(0o755)


def _fake_uv(path, version):
    _executable(
        path,
        f"""#!/bin/sh
if [ "$1" = --version ]; then
    printf 'uv {version}\\n'
else
    printf '%s\\n' "$PWD" > "$UV_TEST_CWD"
    printf '%s\\n' "$@" > "$UV_TEST_ARGS"
fi
""",
    )


def _environment(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    return (
        home,
        fake_bin,
        {
            **os.environ,
            "HOME": str(home),
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "UV_TEST_CWD": str(tmp_path / "cwd.txt"),
            "UV_TEST_ARGS": str(tmp_path / "args.txt"),
        },
    )


def test_installed_symlink_starts_project_from_callers_directory(tmp_path):
    home, fake_bin, env = _environment(tmp_path)
    _fake_uv(fake_bin / "uv", "0.12.23")
    caller = tmp_path / "caller"
    caller.mkdir()

    subprocess.run([str(ROOT / "install.sh")], env=env, check=True)
    link = home / ".local/bin/clive"
    assert link.is_symlink()
    assert link.resolve() == ROOT / "start.sh"

    subprocess.run(
        [str(link), "--config", "user config.toml"],
        cwd=caller,
        env=env,
        check=True,
        timeout=10,
    )

    assert Path(env["UV_TEST_CWD"]).read_text().strip() == str(caller)
    assert Path(env["UV_TEST_ARGS"]).read_text().splitlines() == [
        "run",
        "--project",
        str(ROOT),
        "clive",
        "--config",
        "user config.toml",
    ]
    assert not (home / ".local/share/clive/bin/uv").exists()


@pytest.mark.parametrize("old_version", [None, "0.11.9"])
def test_missing_or_outdated_uv_installs_private_copy(tmp_path, old_version):
    home, fake_bin, env = _environment(tmp_path)
    old_uv = fake_bin / "uv"
    if old_version is not None:
        _fake_uv(old_uv, old_version)
    new_uv = tmp_path / "new-uv"
    _fake_uv(new_uv, "0.12.23")
    env["FAKE_NEW_UV"] = str(new_uv)
    env["UV_BOOTSTRAP_MARK"] = str(tmp_path / "bootstrapped")
    _executable(
        fake_bin / "curl",
        """#!/bin/sh
printf x >> "$UV_BOOTSTRAP_MARK"
while [ "$#" -gt 0 ]; do
    if [ "$1" = -o ]; then
        shift
        output=$1
    fi
    shift
done
cat > "$output" <<'INSTALLER'
#!/bin/sh
mkdir -p "$UV_INSTALL_DIR"
cp "$FAKE_NEW_UV" "$UV_INSTALL_DIR/uv"
chmod +x "$UV_INSTALL_DIR/uv"
INSTALLER
""",
    )

    subprocess.run(
        [str(ROOT / "start.sh"), "--quiet"], env=env, check=True, timeout=10
    )

    assert Path(env["UV_BOOTSTRAP_MARK"]).read_text() == "x"
    assert (home / ".local/share/clive/bin/uv").is_file()
    if old_version is not None:
        assert old_version in old_uv.read_text()
    assert Path(env["UV_TEST_ARGS"]).read_text().splitlines()[-2:] == [
        "clive",
        "--quiet",
    ]

    subprocess.run(
        [str(ROOT / "start.sh"), "--quiet"], env=env, check=True, timeout=10
    )
    assert Path(env["UV_BOOTSTRAP_MARK"]).read_text() == "x"


def test_install_is_idempotent_and_refuses_existing_command(tmp_path):
    home, _fake_bin, env = _environment(tmp_path)
    command = home / ".local/bin/clive"

    subprocess.run([str(ROOT / "install.sh")], env=env, check=True)
    subprocess.run([str(ROOT / "install.sh")], env=env, check=True)
    assert command.resolve() == ROOT / "start.sh"

    command.unlink()
    command.write_text("existing executable")
    result = subprocess.run(
        [str(ROOT / "install.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode != 0
    assert "Refusing to replace existing file" in result.stderr
    assert command.read_text() == "existing executable"


def test_failed_uv_download_does_not_start_clive(tmp_path):
    home, fake_bin, env = _environment(tmp_path)
    _executable(fake_bin / "curl", "#!/bin/sh\nexit 22\n")

    result = subprocess.run(
        [str(ROOT / "start.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert result.returncode == 22
    assert not Path(env["UV_TEST_ARGS"]).exists()
    assert not (home / ".local/share/clive/bin/uv").exists()
