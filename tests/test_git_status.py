import subprocess

from clive.git_status import modified_file_count


def _git(root, *arguments):
    subprocess.run(
        ["git", *arguments],
        cwd=root,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
    )


def test_modified_file_count_includes_staged_and_untracked_files(tmp_path):
    _git(tmp_path, "init")
    (tmp_path / "staged.txt").write_text("staged\n")
    (tmp_path / "untracked.txt").write_text("untracked\n")
    _git(tmp_path, "add", "staged.txt")

    assert modified_file_count(tmp_path, timeout=1) == 2


def test_modified_file_count_is_zero_outside_a_repository(tmp_path):
    assert modified_file_count(tmp_path, timeout=1) == 0
