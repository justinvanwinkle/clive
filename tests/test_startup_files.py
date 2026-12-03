from clive.startup_files import startup_file_paths


def test_plain_relative_path_is_not_reported_as_symlink(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dir").mkdir()
    target = tmp_path / "rules.md"
    target.write_text("rules")

    assert startup_file_paths("dir/../rules.md") == {"path": str(target)}


def test_symlink_traversal_is_reported_even_when_dot_components_cancel_it(
    tmp_path,
):
    (tmp_path / "dir").mkdir()
    (tmp_path / "alias").symlink_to("dir")
    target = tmp_path / "rules.md"
    target.write_text("rules")
    entry = tmp_path / "alias/../rules.md"

    assert startup_file_paths(entry) == {
        "path": str(target),
        "symlink_via": str(entry),
    }
