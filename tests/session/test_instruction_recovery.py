import hashlib

import pytest

from clive.constants import COMPACTION_SUMMARY_PREFIX
from clive.constants import INSTRUCTION_STATE_FILENAME
from clive.instructions import InstructionResolver
from clive.session.history import message_item
from clive.session.instructions import InstructionContext
from clive.session.journal import item_row


@pytest.fixture
def instruction_files(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "AGENTS.md").write_text("Rule A.\n", encoding="utf-8")
    snapshots = tmp_path / "snapshots"
    resolver = InstructionResolver(
        (),
        home=tmp_path / "home",
        config_home=tmp_path / "config",
        codex_home=tmp_path / "codex",
    )
    return root, snapshots, resolver


@pytest.mark.parametrize("reopen", [False, True])
def test_failed_update_commit_then_revert_delivers_reverse_diff(
    tmp_path, instruction_files, make_history, reopen
):
    root, snapshots, resolver = instruction_files
    history_path = tmp_path / "conversation.jsonl"
    history = make_history(history_path)
    context = InstructionContext(
        resolver, root, snapshot_directory=snapshots, history=history
    )
    prefix = context.message()
    source = root / "AGENTS.md"
    source.write_text("Rule B.\n", encoding="utf-8")
    blocker = (snapshots / INSTRUCTION_STATE_FILENAME).with_suffix(".tmp")

    def deliver_and_block_commit(update, update_id):
        history.append(message_item("developer", update), row_id=update_id)
        blocker.mkdir()

    with pytest.raises(IsADirectoryError):
        context.update_message(deliver_and_block_commit)
    blocker.rmdir()
    source.write_text("Rule A.\n", encoding="utf-8")
    if reopen:
        history.close()
        history = make_history(history_path)
        context = InstructionContext(
            resolver, root, snapshot_directory=snapshots, history=history
        )

    def deliver(update, update_id):
        history.append(message_item("developer", update), row_id=update_id)

    delta = context.update_message(deliver)

    assert "-Rule B." in delta
    assert "+Rule A." in delta
    assert context.message() == prefix
    assert context.update_message(deliver) is None
    assert len(history.items()) == 2
    assert context.guard().check((root,)) is None


def test_failed_update_commit_reopen_does_not_duplicate_delivered_diff(
    tmp_path, instruction_files, make_history
):
    root, snapshots, resolver = instruction_files
    history_path = tmp_path / "conversation.jsonl"
    history = make_history(history_path)
    context = InstructionContext(
        resolver, root, snapshot_directory=snapshots, history=history
    )
    prefix = context.message()
    (root / "AGENTS.md").write_text("Rule B.\n", encoding="utf-8")
    blocker = (snapshots / INSTRUCTION_STATE_FILENAME).with_suffix(".tmp")

    def deliver_and_block_commit(update, update_id):
        item = message_item("developer", update + "\n")
        history.append(item, row_id=update_id)
        blocker.mkdir()

    with pytest.raises(IsADirectoryError):
        context.update_message(deliver_and_block_commit)
    blocker.rmdir()
    delivered = history.items()
    history.close()
    history = make_history(history_path)
    resumed = InstructionContext(
        resolver, root, snapshot_directory=snapshots, history=history
    )

    def deliver(update, update_id):
        history.append(message_item("developer", update), row_id=update_id)

    assert resumed.message() == prefix
    assert resumed.update_message(deliver) is None
    assert history.items() == delivered
    assert resumed.guard().check((root,)) is None


def test_undelivered_pending_update_reopen_uses_last_delivered_source(
    tmp_path, instruction_files, make_history
):
    root, snapshots, resolver = instruction_files
    history = make_history(tmp_path / "conversation.jsonl")
    context = InstructionContext(
        resolver, root, snapshot_directory=snapshots, history=history
    )
    prefix = context.message()
    source = root / "AGENTS.md"
    source.write_text("Rule B.\n", encoding="utf-8")

    def unavailable(_update, _update_id):
        message = "journal unavailable"
        raise OSError(message)

    with pytest.raises(OSError, match="journal unavailable"):
        context.update_message(unavailable)
    source.write_text("Rule C.\n", encoding="utf-8")
    resumed = InstructionContext(
        resolver, root, snapshot_directory=snapshots, history=history
    )

    def deliver(update, update_id):
        history.append(message_item("developer", update), row_id=update_id)

    delta = resumed.update_message(deliver)

    assert "-Rule A." in delta
    assert "+Rule C." in delta
    assert "Rule B." not in delta
    assert resumed.message() == prefix
    assert len(history.items()) == 1


def test_compaction_rebase_commit_failure_reopen_loads_current_prefix(
    tmp_path, instruction_files, make_history
):
    root, snapshots, resolver = instruction_files
    history_path = tmp_path / "conversation.jsonl"
    history = make_history(history_path)
    context = InstructionContext(
        resolver, root, snapshot_directory=snapshots, history=history
    )
    prefix = context.message()
    (root / "AGENTS.md").write_text("Rule B.\n", encoding="utf-8")

    def deliver(update, update_id):
        history.append(message_item("developer", update), row_id=update_id)

    context.update_message(deliver)
    _items, _row_ids, through = history.snapshot()
    summary = message_item(
        "developer", f"{COMPACTION_SUMMARY_PREFIX}\nWork completed.</clive>"
    )
    history.rewrite([item_row(summary, kind="summary")], through)
    blocker = (snapshots / INSTRUCTION_STATE_FILENAME).with_suffix(".tmp")
    blocker.mkdir()
    with pytest.raises(IsADirectoryError):
        context.rebase()
    blocker.rmdir()
    history.close()
    history = make_history(history_path)
    resumed = InstructionContext(
        resolver, root, snapshot_directory=snapshots, history=history
    )

    refreshed = resumed.message()

    assert refreshed != prefix
    assert "Rule B." in refreshed
    assert "Rule A." not in refreshed
    assert resumed.update_message(deliver) is None
    assert history.items() == (summary,)
    assert resumed.guard().check((root,)) is None


def test_reopen_in_other_directory_removes_previous_visited_scopes(
    tmp_path, instruction_files, make_history
):
    root, snapshots, resolver = instruction_files
    history = make_history(tmp_path / "conversation.jsonl")
    package = root / "pkg"
    package.mkdir()
    (package / "AGENTS.md").write_text("Package rule.\n", encoding="utf-8")
    context = InstructionContext(
        resolver, root, snapshot_directory=snapshots, history=history
    )
    context.prepare((package,))
    prefix = context.message()
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "AGENTS.md").write_text("Other rule.\n", encoding="utf-8")
    resumed = InstructionContext(
        resolver, other, snapshot_directory=snapshots, history=history
    )

    def deliver(update, update_id):
        history.append(message_item("developer", update), row_id=update_id)

    delta = resumed.update_message(deliver)

    assert "-Rule A." in delta
    assert "-Package rule." in delta
    assert "+Other rule." in delta
    assert resumed.message() == prefix
    assert resumed.update_message(deliver) is None
    assert resumed.guard().check((other,)) is None


def test_failed_source_copy_does_not_publish_final_snapshot(
    tmp_path, instruction_files, make_history
):
    root, snapshots, resolver = instruction_files
    history = make_history(tmp_path / "conversation.jsonl")
    content = b"Rule A.\r\n"
    (root / "AGENTS.md").write_bytes(content)
    snapshots.mkdir()
    copied = snapshots / f"{hashlib.sha256(content).hexdigest()}.md"
    blocker = copied.with_suffix(".tmp")
    blocker.mkdir()
    context = InstructionContext(
        resolver, root, snapshot_directory=snapshots, history=history
    )

    with pytest.raises(IsADirectoryError):
        context.message()
    assert not copied.exists()
    blocker.rmdir()

    assert "Rule A." in context.message()
    assert copied.read_bytes() == content
    assert context.update_message() is None
