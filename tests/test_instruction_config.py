from pathlib import Path

import pytest

from clive.configuration import load_config
from clive.session.rendering import startup_files_display_message


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    return root


def test_startup_counts_loaded_sources_without_rereading(workspace):
    settings = workspace / "settings.toml"
    settings.write_text(
        'system_prompt_file = "prompt.md"\ninstruction_files = ["extra.md"]\n'
    )
    prompt = workspace / "prompt.md"
    prompt.write_text("Hello world!")
    extra = workspace / "extra.md"
    extra.write_text("")
    fallback = workspace / "CLAUDE.md"
    fallback.write_text("Hello world!")
    with load_config(settings, workspace=workspace) as config:
        entries = config.startup_files
        assert all("token_count" in item for item in entries)
        prompt.unlink()
        extra.unlink()
        fallback.unlink()
        notice = startup_files_display_message(entries)
        assert f"Reading {prompt} (6 tok) (system prompt)" in notice
        assert (
            f"Reading {extra} (0 tok) "
            "(additional instructions; whole session)" in notice
        )
        assert f"Reading {fallback} (6 tok) " in notice


def test_config_loads_ancestor_and_package_fallback(workspace):
    (workspace / "AGENTS.md").write_text("Root rules.\n")
    package = workspace / "package"
    package.mkdir()
    (package / "CLAUDE.md").write_text("Package rules.\n")

    with load_config(None, workspace=package) as config:
        entries = [
            item
            for item in config.startup_files
            if Path(item["path"]).name in {"AGENTS.md", "CLAUDE.md"}
        ]
        assert [Path(item["path"]) for item in entries] == [
            workspace / "AGENTS.md",
            package / "CLAUDE.md",
        ]
        assert entries[0]["model_report_instructions"] == "Root rules.\n"
        assert "Package rules." in entries[1]["model_report_instructions"]
        assert "Compatibility" in entries[1]["model_report_instructions"]
        assert all(not item["instructions"] for item in entries)
        assert config.instruction_resolver is not None


def test_config_fallback_order_is_configurable(workspace):
    path = workspace / "settings.toml"
    path.write_text('instruction_fallback_filenames = ["TEAM.md"]\n')
    (workspace / "TEAM.md").write_text("Team rules.\n")
    (workspace / "CLAUDE.md").write_text("Do not load.\n")

    with load_config(path, workspace=workspace) as config:
        entries = [
            item
            for item in config.startup_files
            if "model_report_instructions" in item
        ]
        assert any(Path(item["path"]).name == "TEAM.md" for item in entries)
        assert all(Path(item["path"]).name != "CLAUDE.md" for item in entries)


def test_config_deduplicates_explicit_and_discovered_sources(workspace):
    (workspace / "AGENTS.md").write_text("Root rules.\n")
    alias = workspace / "rules.md"
    alias.symlink_to(workspace / "AGENTS.md")
    path = workspace / "settings.toml"
    path.write_text('instruction_files = ["rules.md", "AGENTS.md"]\n')

    with load_config(path, workspace=workspace) as config:
        entries = [
            item
            for item in config.startup_files
            if "model_report_instructions" in item
        ]
        assert len(entries) == 1
        assert Path(entries[0]["path"]) == workspace / "AGENTS.md"


@pytest.mark.parametrize(
    "name", ["", "../rules.md", "/rules.md", "a/b.md", "*.md", "a?.md"]
)
def test_config_rejects_fallback_paths(workspace, name):
    path = workspace / "settings.toml"
    path.write_text(f'instruction_fallback_filenames = ["{name}"]\n')
    with pytest.raises(ValueError, match="fallback"):
        load_config(path, workspace=workspace)


def test_config_retains_resolver_after_instruction_read_error(workspace):
    (workspace / "AGENTS.md").write_bytes(b"\xff")
    (workspace / "CLAUDE.md").write_text("Must not substitute.\n")

    with load_config(None, workspace=workspace) as config:
        assert config.instruction_resolver is not None
        errors = [
            item["instruction_error"]
            for item in config.startup_files
            if "instruction_error" in item
        ]
        assert len(errors) == 1
        assert "AGENTS.md" in errors[0]
        assert all(
            Path(item["path"]).name != "CLAUDE.md"
            for item in config.startup_files
        )


def test_config_uses_global_home_overrides(workspace, monkeypatch):
    config_home = workspace.parent / "config"
    codex_home = workspace.parent / "codex"
    codex_home.mkdir()
    (codex_home / "AGENTS.md").write_text("Global rules.\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    with load_config(None, workspace=workspace) as config:
        assert any(
            Path(item["path"]) == codex_home / "AGENTS.md"
            for item in config.startup_files
        )


def test_config_prefers_shared_home_instructions(workspace):
    home = Path.home()
    shared = home / "AGENTS.md"
    shared.write_text("Shared rules.\n")
    codex = home / ".codex" / "AGENTS.md"
    codex.parent.mkdir()
    codex.write_text("Must not load.\n")

    with load_config(None, workspace=workspace) as config:
        entries = [item for item in config.startup_files if "scope" in item]
        assert [Path(item["path"]) for item in entries] == [shared]
        assert entries[0]["scope"] == "global"
        assert entries[0]["model_report_instructions"] == "Shared rules.\n"


def test_startup_symlinks_show_entry_paths_and_shorten_home(workspace):
    home = Path.home()
    stored = home / "dotfiles"
    stored.mkdir()
    config_file = stored / "settings.toml"
    config_file.write_text(
        'system_prompt_file = "prompt.md"\ninstruction_files = ["extra.md"]\n'
    )
    (stored / "prompt-source.md").write_text("Custom prompt.")
    (stored / "prompt.md").symlink_to("prompt-source.md")
    (stored / "extra-source.md").write_text("Extra guidance.")
    (stored / "extra.md").symlink_to("extra-source.md")
    (stored / "shared.md").write_text("Shared guidance.")
    (home / "middle.md").symlink_to("dotfiles/shared.md")
    (home / "AGENTS.md").symlink_to("middle.md")
    entry = home / "clive.toml"
    entry.symlink_to("dotfiles/settings.toml")
    project = workspace / ".clive"
    project.mkdir()
    (stored / "project.toml").write_text("")
    (project / ".clive.toml").symlink_to(stored / "project.toml")

    with load_config(entry, workspace=workspace) as config:
        assert config.system_prompt == "Custom prompt."
        notice = startup_files_display_message(config.startup_files)
        assert (
            "Reading ~/dotfiles/settings.toml [symlink via ~/clive.toml] "
            "(30 tok) (user configuration overrides)" in notice
        )
        assert (
            "Reading ~/dotfiles/prompt-source.md "
            "[symlink via ~/dotfiles/prompt.md] (6 tok) (system prompt)"
            in notice
        )
        assert (
            "Reading ~/dotfiles/extra-source.md "
            "[symlink via ~/dotfiles/extra.md] "
            "(6 tok) (additional instructions; whole session)" in notice
        )
        assert (
            "Reading ~/dotfiles/shared.md [symlink via ~/AGENTS.md] "
            "(6 tok) (instructions; scope: global)" in notice
        )
        assert (
            "Reading ~/dotfiles/project.toml "
            f"[symlink via {project}/.clive.toml] "
            "(0 tok) (project configuration overrides)" in notice
        )
        assert "middle.md" not in notice
        assert str(home) not in notice


def test_config_keeps_explicit_compatibility_additions(workspace):
    (workspace / "AGENTS.md").write_text("Root rules.\n")
    (workspace / "CLAUDE.md").write_text("Explicit addition.\n")
    path = workspace / "settings.toml"
    path.write_text('instruction_files = ["CLAUDE.md"]\n')

    with load_config(path, workspace=workspace) as config:
        entries = [
            item
            for item in config.startup_files
            if "model_report_instructions" in item
        ]
        assert [Path(item["path"]).name for item in entries] == [
            "AGENTS.md",
            "CLAUDE.md",
        ]


@pytest.mark.parametrize("value", ["", "relative"])
def test_global_config_home_rejects_relative_environment(
    workspace, monkeypatch, value
):
    config_home = Path.home() / ".config"
    global_path = config_home / "clive" / "AGENTS.md"
    global_path.parent.mkdir(parents=True)
    global_path.write_text("Global clive rules.\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", value)

    with load_config(None, workspace=workspace) as config:
        assert any(
            Path(item["path"]) == global_path for item in config.startup_files
        )
