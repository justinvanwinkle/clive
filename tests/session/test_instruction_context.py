import hashlib

import pytest

from clive.editing.lsp_proposals import LspEditProposals
from clive.instructions import InstructionResolver
from clive.session.instructions import InstructionContext
from clive.tools.arguments import split_tool_input
from clive.tools.lsp import LspTool
from clive.tools.server import RunTool
from clive.workspace_modes import WorkspaceModes


def context(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    resolver = InstructionResolver(
        ("CLAUDE.md", "GEMINI.md", "CONTEXT.md"),
        home=tmp_path / "home",
        config_home=tmp_path / "config",
        codex_home=tmp_path / "codex",
    )
    return root, InstructionContext(resolver, root)


def test_guard_is_immutable_across_parent_refresh_and_detects_removal(tmp_path):
    root, instructions = context(tmp_path)
    source = root / "AGENTS.md"
    source.write_text("Old rules.")
    instructions.message()
    guard = instructions.guard()
    assert guard.check((root,)) is None
    source.write_text("New rules.")
    instructions.update_message()
    assert guard.check((root,)) is not None
    current = instructions.guard()
    assert current.check((root,)) is None
    source.unlink()
    assert current.check((root,)) is not None


def test_guard_does_not_apply_sibling_rules(tmp_path):
    root, instructions = context(tmp_path)
    for name in ("one", "two"):
        package = root / name
        package.mkdir()
        (package / "AGENTS.md").write_text(f"Rules for {name}.")
        instructions.prepare((package,))
    instructions.message()
    guard = instructions.guard()
    (root / "two" / "AGENTS.md").write_text("Changed sibling rules.")
    assert guard.check((root / "one",)) is None
    assert guard.check((root / "two",)) is not None


def test_failed_discovery_can_be_repaired_without_replacing_owner(tmp_path):
    root, instructions = context(tmp_path)
    source = root / "AGENTS.md"
    source.write_bytes(b"\xff")
    with pytest.raises(UnicodeError, match=r"AGENTS\.md"):
        instructions.message()
    source.write_text("Repaired rules.")
    assert "Repaired rules." in instructions.message()
    assert instructions.guard().check((root,)) is None


def test_process_directory_change_refreshes_active_scopes(
    tmp_path, monkeypatch
):
    root, instructions = context(tmp_path)
    (root / "AGENTS.md").write_text("Old workspace.")
    assert "Old workspace." in instructions.message()
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "AGENTS.md").write_text("Current workspace.")
    monkeypatch.chdir(other)
    report = instructions.update_message()
    assert "+Current workspace." in report
    assert "-Old workspace." in report
    assert "Old workspace." in instructions.message()


def test_explicit_duplicate_is_not_loaded_again_as_scoped_context(tmp_path):
    root, first = context(tmp_path)
    source = root / "AGENTS.md"
    source.write_text("Explicit rules.")
    instructions = InstructionContext(
        first.resolver, root, explicit_paths=(source,)
    )
    assert instructions.message().count("Explicit rules.") == 1
    assert instructions.guard().check((root,)) is None


def test_nested_scope_is_delivered_before_retry(tmp_path):
    root, instructions = context(tmp_path)
    (root / "AGENTS.md").write_text("Root rules.")
    package = root / "pkg"
    package.mkdir()
    (package / "CLAUDE.md").write_text("Package rules.")
    initial = instructions.message()
    assert "Root rules." in initial
    assert "Package rules." not in initial
    assert instructions.prepare((package,))
    # A second call in the same model response still has not seen the rules.
    assert instructions.prepare((package,))
    updated = instructions.update_message()
    assert "Package rules." in updated
    assert "Compatibility" in updated
    assert str(package) in updated
    assert not instructions.prepare((package,))


def test_scopes_refresh_and_removed_rules_do_not_survive(tmp_path):
    root, instructions = context(tmp_path)
    rules = root / "AGENTS.md"
    rules.write_text("Old rules.")
    assert "Old rules." in instructions.message()
    rules.write_text("New rules.")
    assert instructions.prepare((root,))
    assert "-Old rules." in instructions.update_message()
    rules.unlink()
    assert instructions.prepare((root,))
    assert "-New rules." in instructions.update_message()
    assert instructions.guard().check((root,)) is None


def test_directory_change_discards_old_target_scopes(tmp_path):
    root, instructions = context(tmp_path)
    package = root / "pkg"
    package.mkdir()
    (package / "AGENTS.md").write_text("Package rules.")
    instructions.prepare((package,))
    instructions.message()
    other = tmp_path / "other"
    other.mkdir()
    instructions.change_directory(other)
    assert "-Package rules." in instructions.update_message()
    assert not instructions.prepare((other,))


def test_independent_contexts_do_not_share_discovery(tmp_path):
    root, first = context(tmp_path)
    second = InstructionContext(first.resolver, root)
    package = root / "pkg"
    package.mkdir()
    (package / "AGENTS.md").write_text("Only the first has visited.")
    first.prepare((package,))
    assert "Only the first" in first.message()
    assert "Only the first" not in second.message()


def test_independent_snapshots_share_instruction_prefix_not_baseline(tmp_path):
    root, first = context(tmp_path)
    rules = "Shared instruction content.\n" * 500
    (root / "AGENTS.md").write_text(rules)
    second = InstructionContext(first.resolver, root)
    reports = [first.message(), second.message()]

    # Cache reuse needs the large shared source before any session nonce.
    prefix = reports[0][: len(rules)]
    assert len(prefix) == len(rules)
    assert reports[1].startswith(prefix)
    assert reports[0] != reports[1]
    first.rebase()
    assert first.message() not in reports


def test_preflight_known_file_and_run_cwd_are_scoped(tmp_path):
    root, instructions = context(tmp_path)
    package = root / "pkg"
    package.mkdir()
    (package / "AGENTS.md").write_text("Package rules.")
    instructions.message()
    result = instructions.before_tool(str(package), RunTool(None))
    assert "not executed" in result.text
    assert "Package rules." in instructions.update_message()
    hover = LspTool(
        root,
        "hover",
        "textDocument/hover",
        "position",
        "Hover.",
        ({"extensions": (".py",)},),
        proposals=LspEditProposals(tmp_path),
        workspace_modes=WorkspaceModes(root, lambda _root: ()),
    )
    assert (
        instructions.before_tool(
            str(root),
            hover.from_dict(
                *split_tool_input(root, path="pkg/file.py", line=1, character=1)
            ),
        )
        is None
    )


def test_instruction_update_preserves_prefix_and_emits_diff_once(tmp_path):
    root, instructions = context(tmp_path)
    source = root / "AGENTS.md"
    source.write_text("Original rule.\n")
    prefix = instructions.message()
    source.write_text("Revised rule.\n")
    assert instructions.message() == prefix
    update = instructions.update_message()
    assert "-Original rule." in update
    assert "+Revised rule." in update
    assert instructions.update_message() is None
    assert instructions.message() == prefix
    assert instructions.guard().check((root,)) is None


def test_rebase_loads_current_sources_as_new_prefix(tmp_path):
    root, instructions = context(tmp_path)
    source = root / "AGENTS.md"
    source.write_text("Original rule.\n")
    prefix = instructions.message()
    source.write_text("Revised rule.\n")
    instructions.rebase()
    refreshed = instructions.message()
    assert refreshed != prefix
    assert "Revised rule." in refreshed
    assert "Original rule." not in refreshed
    assert instructions.update_message() is None


def test_session_copies_exact_bytes_and_restores_delivered_versions(tmp_path):
    root, initial = context(tmp_path)
    source = root / "AGENTS.md"
    original = b"Original rule.\r\n"
    source.write_bytes(original)
    snapshots = tmp_path / "session" / "instructions"
    first = InstructionContext(
        initial.resolver, root, snapshot_directory=snapshots
    )
    prefix = first.message()
    copy = snapshots / f"{hashlib.sha256(original).hexdigest()}.md"
    assert copy.read_bytes() == original
    source.write_text("Revised rule.\n")
    assert "+Revised rule." in first.update_message()
    resumed = InstructionContext(
        initial.resolver, root, snapshot_directory=snapshots
    )
    assert resumed.message() == prefix
    assert resumed.update_message() is None
    source.write_text("Third rule.\n")
    delta = resumed.update_message()
    assert "-Revised rule." in delta
    assert "+Third rule." in delta
    assert copy.read_bytes() == original


def test_failed_update_delivery_retries_without_losing_diff(tmp_path):
    root, instructions = context(tmp_path)
    source = root / "AGENTS.md"
    source.write_text("Original rule.\n")
    prefix = instructions.message()
    source.write_text("Revised rule.\n")

    def unavailable(_report, _update_id):
        message = "Journal unavailable"
        raise OSError(message)

    with pytest.raises(OSError, match="Journal unavailable"):
        instructions.update_message(unavailable)
    assert instructions.message() == prefix
    assert instructions.guard().check((root,)) is not None
    assert "+Revised rule." in instructions.update_message()


def test_invalid_update_preserves_baseline_until_source_repaired(tmp_path):
    root, instructions = context(tmp_path)
    source = root / "AGENTS.md"
    source.write_text("Original rule.\n")
    prefix = instructions.message()
    source.write_bytes(b"\xff")
    with pytest.raises(UnicodeError):
        instructions.update_message()
    assert instructions.message() == prefix
    source.write_text("Repaired rule.\n")
    delta = instructions.update_message()
    assert "-Original rule." in delta
    assert "+Repaired rule." in delta


def test_explicit_source_changes_invalidate_guard_and_append_diff(tmp_path):
    root, initial = context(tmp_path)
    source = tmp_path / "extra.md"
    source.write_text("Original explicit rule.\n")
    instructions = InstructionContext(
        initial.resolver, root, explicit_paths=(source,)
    )
    prefix = instructions.message()
    guard = instructions.guard()
    source.write_text("Revised explicit rule.\n")
    assert guard.check((root,)) is not None
    delta = instructions.update_message()
    assert "+Revised explicit rule." in delta
    assert instructions.message() == prefix
    assert instructions.guard().check((root,)) is None


def test_removed_preferred_source_appends_fallback_and_removal(tmp_path):
    root, instructions = context(tmp_path)
    preferred = root / "AGENTS.md"
    preferred.write_text("Preferred rule.\n")
    (root / "CLAUDE.md").write_text("Fallback rule.\n")
    prefix = instructions.message()
    preferred.unlink()
    delta = instructions.update_message()
    assert "-Preferred rule." in delta
    assert "+Fallback rule." in delta
    assert instructions.message() == prefix
    assert instructions.guard().check((root,)) is None


def test_restored_empty_scope_detects_new_instruction_file(tmp_path):
    root, initial = context(tmp_path)
    package = root / "pkg"
    package.mkdir()
    snapshots = tmp_path / "session" / "instructions"
    first = InstructionContext(
        initial.resolver, root, snapshot_directory=snapshots
    )
    prefix = first.message()
    assert not first.prepare((package,))
    assert first.update_message() is None
    resumed = InstructionContext(
        initial.resolver, root, snapshot_directory=snapshots
    )
    assert resumed.message() == prefix
    (package / "AGENTS.md").write_text("New package rule.\n")
    assert "+New package rule." in resumed.update_message()


def test_pending_compaction_rebase_survives_context_reopen(tmp_path):
    root, initial = context(tmp_path)
    source = root / "AGENTS.md"
    source.write_text("Original rule.\n")
    snapshots = tmp_path / "session" / "instructions"
    first = InstructionContext(
        initial.resolver, root, snapshot_directory=snapshots
    )
    prefix = first.message()
    source.write_text("Current rule.\n")
    first.update_message()
    first.rebase()
    resumed = InstructionContext(
        initial.resolver, root, snapshot_directory=snapshots
    )
    refreshed = resumed.message()
    assert refreshed != prefix
    assert "Current rule." in refreshed
    assert "Original rule." not in refreshed
    assert resumed.update_message() is None


def test_failed_prefix_recording_is_retried_without_changing_prefix(tmp_path):
    root, instructions = context(tmp_path)
    (root / "AGENTS.md").write_text("Rule.\n")

    def unavailable(_report):
        message = "Transcript unavailable"
        raise OSError(message)

    with pytest.raises(OSError, match="Transcript unavailable"):
        instructions.record_prefix(unavailable)
    prefix = instructions.message()
    recorded = []
    assert instructions.record_prefix(recorded.append) == prefix
    assert instructions.record_prefix(recorded.append) == prefix
    assert recorded == [prefix]
