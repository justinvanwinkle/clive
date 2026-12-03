import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from clive.instructions import InstructionResolver

ALWAYS_ON_RULE_FIRST = """\
---
trigger: always_on
---

# First rule
"""

ALWAYS_ON_RULE_SECOND = """\
---
trigger: always_on
---

# Second rule
"""

MANUAL_RULE = """\
---
trigger: manual
---

# Ignored manual rule
"""

INVALID_TRIGGER_RULE = """\
---
trigger: alwaysOn
---

# Invalid trigger
"""

UNCLOSED_FRONTMATTER_RULE = """\
---
trigger: always_on
# Unclosed
"""


def resolver(root, fallbacks=("CLAUDE.md", "GEMINI.md", "CONTEXT.md")):
    return InstructionResolver(
        fallbacks,
        home=root / "home",
        config_home=root / "config",
        codex_home=root / "codex",
    )


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def sources(entries):
    return [Path(entry["path"]) for entry in entries]


def test_root_to_folder_chain_selects_per_scope(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    root = write(repo / "AGENTS.md", "root rules")
    write(repo / "CLAUDE.md", "ignored root")
    package = write(repo / "pkg" / "CLAUDE.md", "package rules")
    leaf = write(repo / "pkg" / "src" / "AGENTS.md", "source rules")
    write(repo / "other" / "AGENTS.md", "unrelated")

    entries = resolver(tmp_path).discover(leaf.parent)

    assert sources(entries) == [root, package, leaf]
    assert entries[0]["model_report_instructions"] == "root rules"
    assert entries[1]["compatibility"] is True
    assert entries[2]["compatibility"] is False
    assert entries[1]["scope"] == str(package.parent)
    assert "package rules" in entries[1]["model_report_instructions"]
    assert "capabilities" in entries[1]["model_report_instructions"]
    assert "unrelated" not in str(entries)
    assert "ignored root" not in str(entries)


def test_parent_fallback_survives_child_native(tmp_path):
    repo = tmp_path / "repo"
    write(repo / ".git", "gitdir: somewhere")
    root = write(repo / "CLAUDE.md", "root")
    child = write(repo / "pkg" / "AGENTS.md", "child")

    assert sources(resolver(tmp_path).discover(child.parent)) == [root, child]


@pytest.mark.parametrize("preferred", ["AGENTS.md", "AGENTS.override.md"])
def test_empty_preferred_file_suppresses_fallback(tmp_path, preferred):
    write(tmp_path / "AGENTS.md", "native")
    selected = write(tmp_path / preferred, "")
    write(tmp_path / "CLAUDE.md", "fallback")

    entries = resolver(tmp_path).discover(tmp_path)

    assert sources(entries) == [selected]
    assert entries[0]["model_report_instructions"] == ""


def test_no_project_root_only_checks_current_directory(tmp_path):
    write(tmp_path / "AGENTS.md", "outside")
    selected = write(tmp_path / "folder" / "AGENTS.md", "inside")

    assert sources(resolver(tmp_path).discover(selected.parent)) == [selected]


def test_nearest_git_boundary_excludes_outer_project(tmp_path):
    (tmp_path / ".git").mkdir()
    write(tmp_path / "AGENTS.md", "outer")
    inner = tmp_path / "inner"
    write(inner / ".git", "gitdir: external")
    selected = write(inner / "AGENTS.md", "inner")
    (inner / "src").mkdir()

    assert sources(resolver(tmp_path).discover(inner / "src")) == [selected]


def test_global_candidates_choose_one_and_precede_project(tmp_path):
    candidates = [
        tmp_path / "home/AGENTS.override.md",
        tmp_path / "home/AGENTS.md",
        tmp_path / "config/clive/AGENTS.override.md",
        tmp_path / "config/clive/AGENTS.md",
        tmp_path / "codex/AGENTS.override.md",
        tmp_path / "codex/AGENTS.md",
        tmp_path / "config/opencode/AGENTS.md",
        tmp_path / "home/.claude/CLAUDE.md",
    ]
    for candidate in candidates:
        write(candidate, candidate.name)
    project = write(tmp_path / "repo/AGENTS.md", "project")
    discovery = resolver(tmp_path)

    for index, candidate in enumerate(candidates):
        entries = discovery.discover(project.parent)
        assert sources(entries) == [candidate, project]
        assert entries[0]["scope"] == "global"
        assert entries[0]["compatibility"] is (index >= 4)
        candidate.unlink()


@pytest.mark.parametrize("name", ["AGENTS.override.md", "AGENTS.md"])
def test_empty_global_suppresses_other_agents(tmp_path, name):
    selected = write(tmp_path / "home" / name, "")
    write(tmp_path / "config/clive/AGENTS.md", "ignored")
    write(tmp_path / "codex/AGENTS.md", "ignored")
    write(tmp_path / "home/.claude/CLAUDE.md", "ignored")

    assert sources(resolver(tmp_path).discover(tmp_path)) == [selected]


@pytest.mark.parametrize(
    "failure", ["invalid_utf8", "broken_symlink", "unreadable"]
)
def test_home_instruction_failure_does_not_fall_back(tmp_path, failure):
    selected = write(tmp_path / "home/AGENTS.md", "rules")
    write(tmp_path / "codex/AGENTS.md", "must not load")
    if failure == "invalid_utf8":
        selected.write_bytes(b"\xff")
    elif failure == "broken_symlink":
        selected.unlink()
        selected.symlink_to(tmp_path / "missing")
    else:
        selected.chmod(0)
    try:
        with pytest.raises((OSError, UnicodeError), match=r"AGENTS\.md"):
            resolver(tmp_path).discover(tmp_path)
    finally:
        if failure == "unreadable":
            selected.chmod(0o600)


def test_home_symlink_is_native_and_deduplicated_with_project(tmp_path):
    canonical = write(tmp_path / "dotfiles/rules.md", "shared rules")
    home = tmp_path / "home"
    home.mkdir()
    (home / "AGENTS.md").symlink_to(canonical)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "AGENTS.md").symlink_to(canonical)
    write(tmp_path / "codex/AGENTS.md", "must not load")

    entries = resolver(tmp_path).discover(repo)

    assert sources(entries) == [canonical]
    assert entries[0]["scopes"] == ("global", str(repo))
    assert entries[0]["compatibility"] is False
    assert entries[0]["model_report_instructions"] == "shared rules"
    assert entries[0]["symlink_via"] == str(home / "AGENTS.md")


def test_global_symlinked_directory_keeps_entry_path(tmp_path):
    target = write(tmp_path / "dotfiles/clive/AGENTS.md", "rules")
    (tmp_path / "config").symlink_to(target.parent.parent)

    entry = resolver(tmp_path).discover(tmp_path)[0]

    assert entry["path"] == str(target)
    assert entry["symlink_via"] == str(tmp_path / "config/clive/AGENTS.md")


def test_custom_fallback_order_is_respected(tmp_path):
    write(tmp_path / "CLAUDE.md", "second")
    selected = write(tmp_path / "TEAM.md", "first")

    entries = resolver(tmp_path, ("TEAM.md", "CLAUDE.md")).discover(tmp_path)

    assert sources(entries) == [selected]
    assert entries[0]["compatibility"] is True


def test_file_discovery_refreshes_after_changes(tmp_path):
    write(tmp_path / ".git", "gitdir: somewhere")
    root = write(tmp_path / "AGENTS.md", "root")
    child = write(tmp_path / "pkg/CLAUDE.md", "before")
    discovery = resolver(tmp_path)
    target = child.parent / "not-created.py"
    assert sources(discovery.discover(target.parent)) == [root, child]
    write(child, "after")
    assert "after" in str(discovery.discover(target.parent))
    preferred = write(child.parent / "AGENTS.md", "native")
    assert sources(discovery.discover(target.parent)) == [root, preferred]
    assert sources(discovery.discover(tmp_path)) == [root]


def test_symlink_sources_are_deduplicated_without_losing_scopes(tmp_path):
    write(tmp_path / ".git", "gitdir: somewhere")
    root = write(tmp_path / "AGENTS.md", "rules")
    child = tmp_path / "pkg"
    child.mkdir()
    (child / "AGENTS.md").symlink_to(root)

    entries = resolver(tmp_path).discover(child)

    assert sources(entries) == [root]
    assert entries[0]["scopes"] == (str(tmp_path), str(child))


def test_invalid_utf8_is_not_replaced_by_fallback(tmp_path):
    source = tmp_path / "AGENTS.md"
    source.write_bytes(b"\xff")
    write(tmp_path / "CLAUDE.md", "must not substitute")

    with pytest.raises(UnicodeError, match=r"AGENTS\.md"):
        resolver(tmp_path).discover(tmp_path)


@pytest.mark.parametrize("name", ["", "../CLAUDE.md", "/rules", "a/b"])
def test_fallback_names_must_be_plain_filenames(tmp_path, name):
    with pytest.raises(ValueError, match="filename"):
        resolver(tmp_path, (name,))


def test_missing_instructions_returns_empty_tuple(tmp_path):
    assert resolver(tmp_path).discover(tmp_path) == ()


def test_broken_preferred_symlink_is_not_replaced(tmp_path):
    (tmp_path / "AGENTS.md").symlink_to(tmp_path / "missing")
    write(tmp_path / "CLAUDE.md", "must not substitute")

    with pytest.raises(OSError, match=r"AGENTS\.md"):
        resolver(tmp_path).discover(tmp_path)


def test_native_content_preserves_line_endings(tmp_path):
    (tmp_path / "AGENTS.md").write_bytes(b"first\r\nsecond\r\n")

    entries = resolver(tmp_path).discover(tmp_path)

    assert entries[0]["model_report_instructions"] == "first\r\nsecond\r\n"


def test_native_and_compatibility_digests_identify_the_bytes(tmp_path):
    source = write(tmp_path / "AGENTS.md", "abc")
    entry = resolver(tmp_path).discover(tmp_path)[0]
    assert entry["instructions"] is False
    assert entry["digest"] == "ba7816bf8f01"
    assert entry["source_digest"] == "ba7816bf8f01"
    source.rename(tmp_path / "CLAUDE.md")
    entry = resolver(tmp_path).discover(tmp_path)[0]
    assert entry["source_digest"] == "ba7816bf8f01"
    assert entry["digest"] != entry["source_digest"]


def test_unreadable_preferred_file_is_not_replaced(tmp_path):
    selected = write(tmp_path / "AGENTS.md", "private")
    write(tmp_path / "CLAUDE.md", "must not substitute")
    selected.chmod(0)
    try:
        with pytest.raises(OSError, match=r"AGENTS\.md"):
            resolver(tmp_path).discover(tmp_path)
    finally:
        selected.chmod(0o600)


def test_explicit_source_preserves_raw_bytes_without_compatibility(tmp_path):
    source = tmp_path / "CLAUDE.md"
    source.write_bytes(b"first\r\nsecond\r\n")
    discovery = resolver(tmp_path)

    scoped = discovery.discover(tmp_path)[0]
    explicit = discovery.read_explicit(source)

    assert scoped["source_content"] == "first\r\nsecond\r\n"
    assert scoped["compatibility"] is True
    assert explicit["source_content"] == "first\r\nsecond\r\n"
    assert explicit["model_report_instructions"] == "first\r\nsecond\r\n"
    assert explicit["explicit"] is True
    assert explicit["scopes"] == ("global",)
    assert explicit["compatibility"] is False


def test_cached_source_detects_same_size_edit_with_restored_mtime(tmp_path):
    source = write(tmp_path / "AGENTS.md", "before")
    discovery = resolver(tmp_path)
    original = discovery.discover(tmp_path)[0]
    previous = source.stat()
    source.write_text("after!", encoding="utf-8")
    os.utime(source, ns=(previous.st_atime_ns, previous.st_mtime_ns))

    updated = discovery.discover(tmp_path)[0]

    assert updated["source_content"] == "after!"
    assert updated["source_digest"] != original["source_digest"]


def test_cached_source_detects_atomic_replacement(tmp_path):
    source = write(tmp_path / "AGENTS.md", "before")
    discovery = resolver(tmp_path)
    original = discovery.discover(tmp_path)[0]
    previous = source.stat()
    replacement = write(tmp_path / "replacement", "after!")
    os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    replacement.replace(source)

    updated = discovery.discover(tmp_path)[0]

    assert updated["source_content"] == "after!"
    assert updated["source_digest"] != original["source_digest"]


def test_cached_source_detects_symlink_retargeting(tmp_path):
    first = write(tmp_path / "first", "before")
    second = write(tmp_path / "second", "after!")
    source = tmp_path / "AGENTS.md"
    source.symlink_to(first)
    discovery = resolver(tmp_path)
    assert sources(discovery.discover(tmp_path)) == [first]
    source.unlink()
    source.symlink_to(second)

    updated = discovery.discover(tmp_path)[0]

    assert updated["path"] == str(second)
    assert updated["source_content"] == "after!"
    assert updated["symlink_via"] == str(source)


def test_cached_results_do_not_share_mutable_entries(tmp_path):
    source = write(tmp_path / "AGENTS.md", "rules")
    discovery = resolver(tmp_path)
    entry = discovery.discover(tmp_path)[0]
    entry["scopes"] = ("changed",)
    entry["model_report_instructions"] = "changed"

    refreshed = discovery.discover(tmp_path)[0]

    assert refreshed["scopes"] == (str(tmp_path),)
    assert refreshed["model_report_instructions"] == "rules"
    assert sources((refreshed,)) == [source]


def test_concurrent_discovery_keeps_scope_metadata_independent(tmp_path):
    write(tmp_path / ".git", "gitdir: elsewhere")
    source = write(tmp_path / "AGENTS.md", "shared")
    folders = [tmp_path / str(index) for index in range(8)]
    for folder in folders:
        folder.mkdir()
        (folder / "AGENTS.md").symlink_to(source)
    discovery = resolver(tmp_path)

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [
            executor.submit(discovery.discover, path) for path in folders
        ]
        results = [future.result(timeout=5) for future in futures]

    for folder, entries in zip(folders, results, strict=True):
        assert entries[0]["scopes"] == (str(tmp_path), str(folder))
        assert entries[0]["source_content"] == "shared"


def test_explicit_missing_source_is_an_error(tmp_path):
    with pytest.raises(OSError, match="missing"):
        resolver(tmp_path).read_explicit(tmp_path / "missing")


def test_unchanged_source_can_be_discovered_without_reopening(tmp_path):
    source = write(tmp_path / "AGENTS.md", "cached rules")
    # Audit hooks cannot be removed, so isolate the real filesystem probe.
    script = """
import sys
from pathlib import Path
from clive.instructions import InstructionResolver

def main():
    root = Path(sys.argv[1])
    source = root / "AGENTS.md"
    resolver = InstructionResolver(
        (), home=root / "home", config_home=root / "config",
        codex_home=root / "codex",
    )
    original = resolver.discover(root)

    def reject_source_read(event, arguments):
        if event == "open" and arguments[0] == str(source):
            raise RuntimeError("unchanged instruction source was reopened")

    sys.addaudithook(reject_source_read)
    assert resolver.discover(root) == original
    explicit = resolver.read_explicit(source)
    assert explicit["source_content"] == "cached rules"

main()
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(source.parent)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("failure", ["invalid_utf8", "unreadable", "deleted"])
def test_cached_source_does_not_hide_later_errors(tmp_path, failure):
    source = write(tmp_path / "AGENTS.md", "initial rules")
    discovery = resolver(tmp_path)
    discovery.read_explicit(source)
    if failure == "invalid_utf8":
        source.write_bytes(b"\xff")
    elif failure == "unreadable":
        source.chmod(0)
    else:
        source.unlink()
    try:
        with pytest.raises((OSError, UnicodeError), match=r"AGENTS\.md"):
            discovery.read_explicit(source)
    finally:
        if failure == "unreadable":
            source.chmod(0o600)


def test_global_rules_directory_loads_sorted_rules_and_suppresses_agents(
    tmp_path,
):
    second = write(
        tmp_path / "home/.agents/rules/02-second.md", ALWAYS_ON_RULE_SECOND
    )
    first = write(
        tmp_path / "home/.agents/rules/01-first.md", ALWAYS_ON_RULE_FIRST
    )
    write(tmp_path / "home/.agents/rules/03-manual.md", MANUAL_RULE)
    write(tmp_path / "home/AGENTS.md", "suppressed global agents")
    project = write(tmp_path / "repo/AGENTS.md", "project rules")

    entries = resolver(tmp_path).discover(project.parent)

    assert sources(entries) == [first, second, project]
    assert entries[0]["scope"] == "global"
    assert entries[0]["model_report_instructions"] == "# First rule\n"
    assert entries[0]["source_content"] == ALWAYS_ON_RULE_FIRST
    assert entries[1]["scope"] == "global"
    assert entries[1]["model_report_instructions"] == "# Second rule\n"
    assert entries[2]["scope"] == str(project.parent)


def test_project_rules_directory_suppresses_directory_fallbacks(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    rule = write(repo / ".agents/rules/01-rule.md", ALWAYS_ON_RULE_FIRST)
    write(repo / "AGENTS.md", "suppressed root agents")
    write(repo / "CLAUDE.md", "suppressed root claude")

    entries = resolver(tmp_path).discover(repo)

    assert sources(entries) == [rule]
    assert entries[0]["scope"] == str(repo)
    assert entries[0]["model_report_instructions"] == "# First rule\n"


@pytest.mark.parametrize(
    "content", [INVALID_TRIGGER_RULE, UNCLOSED_FRONTMATTER_RULE]
)
def test_invalid_rule_frontmatter_fails_without_fallback(tmp_path, content):
    write(tmp_path / "home/.agents/rules/01-bad.md", content)
    write(tmp_path / "home/AGENTS.md", "must not substitute")

    with pytest.raises(OSError, match=r"01-bad\.md"):
        resolver(tmp_path).discover(tmp_path)
