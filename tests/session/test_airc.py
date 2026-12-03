import json
import queue
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from clive.providers.http import Cancellation
from clive.session.airc import AircChannel
from clive.session.airc import AircTool
from tests.tool_server import execute_tool


@pytest.fixture
def channel(tmp_path):
    channel = AircChannel(
        tmp_path / "airc.jsonl", max_message_chars=1000, read_limit=2
    )
    yield channel
    channel.close()


def result_body(result):
    return result.details


def test_public_posts_keep_sender_identity_and_allow_every_participant(channel):
    alice = channel.register("alice", kind="agent")
    bob = channel.register("bob", kind="child")
    tool = AircTool(alice)
    result = execute_tool(tool, {"action": "post", "text": "@bob progress?"})
    assert not result.failed
    assert result_body(result)["sender"] == "alice"
    assert alice.read()["messages"] == bob.read()["messages"]
    assert bob.read()["participants"] == [
        {"name": "alice", "kind": "agent"},
        {"name": "bob", "kind": "child"},
    ]
    spoof = execute_tool(
        tool, {"action": "post", "sender": "bob", "text": "hello"}
    )
    assert spoof.failed
    with pytest.raises(ValueError, match="registered participant"):
        channel.post("alice", "hello")
    assert len(bob.read()["messages"]) == 1


def test_mentions_are_exact_case_sensitive_tokens_and_report_unknown(channel):
    alice = channel.register("alice", kind="agent")
    child = channel.register("bki9Ed", kind="child")
    text = (
        "@alice, @bki9Ed: hi @alice @alice-long @Alice "
        "mail@alice example/@alice @bki9ed"
    )
    posted = channel.post("user", text)
    assert posted["mentions"] == ["alice", "bki9Ed"]
    assert posted["unresolved_mentions"] == ["alice-long", "Alice", "bki9ed"]
    assert [item["id"] for item in alice.pending()] == [posted["id"]]
    assert child.pending()[0]["text"] == text


def test_read_and_acknowledgment_do_not_drop_later_notifications(channel):
    alice = channel.register("alice", kind="agent")
    first = channel.post("user", "@alice first")
    snapshot = alice.pending()
    second = channel.post("user", "@alice second")
    assert len(alice.read()["messages"]) == 2
    assert len(alice.pending()) == 2
    alice.acknowledge(item["id"] for item in snapshot)
    assert [item["id"] for item in alice.pending()] == [second["id"]]
    alice.acknowledge([first["id"]])
    assert [item["id"] for item in alice.pending()] == [second["id"]]


def test_history_pages_restore_without_replaying_notifications(tmp_path):
    path = tmp_path / "airc.jsonl"
    channel = AircChannel(path, max_message_chars=1000, read_limit=2)
    alice = channel.register("alice", kind="agent")
    for number in range(3):
        channel.post("user", f"@alice message {number}")
    first = alice.read()
    assert first["next_after"] == 2
    assert first["more"]
    second = alice.read(first["next_after"])
    assert [item["text"] for item in second["messages"]] == ["@alice message 2"]
    assert second["next_after"] == 3
    assert not second["more"]
    channel.close()
    restored = AircChannel(path, max_message_chars=1000, read_limit=2)
    notifications = queue.Queue()
    try:
        alice = restored.register(
            "alice", kind="agent", on_message=notifications.put
        )
        assert alice.read() == first
        assert alice.pending() == []
        assert notifications.empty()
        assert alice.post("new")["id"] == 4
        assert notifications.get_nowait()["text"] == "new"
    finally:
        restored.close()


def test_concurrent_posts_have_unique_ordered_ids_and_pending_notifications(
    tmp_path,
):
    channel = AircChannel(
        tmp_path / "airc.jsonl", max_message_chars=1000, read_limit=100
    )
    try:
        alice = channel.register("alice", kind="agent")
        with ThreadPoolExecutor(max_workers=8) as workers:
            futures = [
                workers.submit(channel.post, "user", f"@alice {index}")
                for index in range(40)
            ]
            posts = [future.result(timeout=3) for future in futures]
        assert sorted(item["id"] for item in posts) == list(range(1, 41))
        assert [item["id"] for item in alice.pending()] == list(range(1, 41))
        assert alice.pending() == alice.read()["messages"]
    finally:
        channel.close()


def test_callbacks_receive_unmentioned_text_outside_lock_after_persistence(
    channel, tmp_path
):
    observed = queue.Queue()

    def callback(message):
        observed.put(channel.read()["messages"])
        if message["text"] == "first":
            persisted = json.loads((tmp_path / "airc.jsonl").read_text())
            assert persisted["id"] == message["id"]
            channel.post("user", "second")

    channel.register("child", kind="child", on_message=callback)
    thread = threading.Thread(
        target=channel.post, args=("user", "first"), daemon=True
    )
    thread.start()
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert [item["text"] for item in observed.get_nowait()] == ["first"]
    assert [item["text"] for item in observed.get_nowait()] == [
        "first",
        "second",
    ]


def test_closed_registration_cannot_post_or_receive_after_replacement(channel):
    observed = queue.Queue()
    old = channel.register("child", kind="child", on_message=observed.put)
    with pytest.raises(ValueError, match="already registered"):
        channel.register("child", kind="child")
    old.close()
    new = channel.register("child", kind="child")
    old.close()
    channel.post("user", "@child still here")
    assert observed.empty()
    assert len(new.pending()) == 1
    with pytest.raises(ValueError, match="no longer registered"):
        old.post("cannot impersonate replacement")
    with pytest.raises(ValueError, match="no longer registered"):
        old.pending()


def test_callback_failure_preserves_post_and_other_deliveries(channel):
    observed = queue.Queue()

    def fail(message):
        del message
        reason = "monitor failed"
        raise RuntimeError(reason)

    channel.register("broken", kind="child", on_message=fail)
    healthy = channel.register("healthy", kind="child", on_message=observed.put)
    result = execute_tool(
        AircTool(healthy), {"action": "post", "text": "@broken @healthy hello"}
    )
    assert result.failed
    posted = result_body(result)
    assert posted["posted"] is True
    assert "Do not repost" in posted["error"]
    assert posted["delivery_errors"] == [
        {"participant": "broken", "error": "RuntimeError: monitor failed"}
    ]
    assert observed.get_nowait()["id"] == posted["id"]
    assert healthy.read()["messages"][0]["text"] == posted["text"]
    assert healthy.pending()[0]["id"] == posted["id"]


def test_returned_messages_do_not_mutate_channel_or_pending_state(channel):
    alice = channel.register("alice", kind="agent")
    posted = alice.post("@alice hello")
    posted["mentions"].clear()
    pending = alice.pending()
    pending[0]["text"] = "changed"
    pending[0]["mentions"].clear()
    read = alice.read()
    read["messages"][0]["text"] = "changed again"
    assert alice.pending()[0]["text"] == "@alice hello"
    assert alice.read()["messages"][0]["mentions"] == ["alice"]


@pytest.mark.parametrize(
    "arguments",
    [
        None,
        {},
        {"action": "unknown"},
        {"action": "post"},
        {"action": "post", "text": " "},
        {"action": "post", "text": "x" * 1001},
        {"action": "post", "text": "hello", "after": 0},
        {"action": "read", "text": "hello"},
        {"action": "read", "after": True},
        {"action": "read", "after": -1},
        {"action": "read", "after": 1},
        {"action": "read", "background": True},
        {"action": "read", "key": ""},
        {"action": "read", "key": None},
    ],
)
def test_invalid_tool_arguments_fail_without_posting(channel, arguments):
    tool = AircTool(channel.register("alice", kind="agent"))
    assert execute_tool(tool, arguments).failed
    assert channel.read()["messages"] == []


@pytest.mark.parametrize("name", [None, "", "@alice", "a b", "../a"])
def test_invalid_participant_ids_fail(channel, name):
    with pytest.raises(ValueError, match="participant ID"):
        channel.register(name, kind="agent")


def test_missing_closed_and_cancelled_contexts_report_errors(channel):
    assert execute_tool(AircTool(None), {"action": "read"}).failed
    tool = AircTool(channel.register("alice", kind="agent"))
    cancel = Cancellation()
    cancel.cancel()
    assert execute_tool(
        tool, {"action": "post", "text": "hello"}, cancel
    ).failed
    assert channel.read()["messages"] == []
    channel.close()
    assert execute_tool(tool, {"action": "read"}).failed


def test_persistence_failure_does_not_notify_or_allocate_message(tmp_path):
    path = tmp_path / "missing" / "airc.jsonl"
    channel = AircChannel(path, max_message_chars=1000, read_limit=2)
    try:
        child = channel.register("child", kind="child")
        with pytest.raises(FileNotFoundError):
            channel.post("user", "@child unavailable")
        assert child.pending() == []
        path.parent.mkdir()
        assert channel.post("user", "@child available")["id"] == 1
    finally:
        channel.close()


def test_corrupt_transcript_reports_its_location(tmp_path):
    path = tmp_path / "airc.jsonl"
    path.write_text('{"id": 1}\n', encoding="utf-8")
    with pytest.raises(ValueError, match=r"airc.jsonl:1"):
        AircChannel(path, max_message_chars=1000, read_limit=2)


def test_interrupt_text_has_no_channel_control_effect(channel):
    child = channel.register("child", kind="child")
    posted = channel.post("user", "/interrupt @child explain the delay")
    assert posted["text"] == "/interrupt @child explain the delay"
    assert child.pending()[0]["text"] == posted["text"]
    assert child.post("still registered")["sender"] == "child"


def test_post_accepts_exact_character_limit_and_preserves_unicode(channel):
    text = "\N{LATIN SMALL LETTER E WITH ACUTE}" * 1000
    assert channel.post("user", text)["text"] == text
    assert channel.read()["messages"][0]["text"] == text


@pytest.mark.parametrize("kind", ["agent", "child"])
def test_user_named_participant_is_distinct_from_human_posts(channel, kind):
    participant = channel.register("user", kind=kind)
    human = channel.post("user", "@user report progress")
    tool = AircTool(participant)
    reply = result_body(
        execute_tool(tool, {"action": "post", "text": "working"})
    )
    assert human["sender"] == reply["sender"] == "user"
    assert human["sender_kind"] == "user"
    assert reply["sender_kind"] == kind
    assert [item["sender_kind"] for item in channel.read()["messages"]] == [
        "user",
        kind,
    ]
    assert participant.pending()[0]["id"] == human["id"]
    spoof = execute_tool(
        tool, {"action": "post", "text": "human", "sender_kind": "user"}
    )
    assert spoof.failed
    assert len(channel.read()["messages"]) == 2


def test_participant_reads_report_own_identity_without_varying_catalog(channel):
    first = AircTool(channel.register("first", kind="agent"))
    second = AircTool(channel.register("second", kind="child"))
    assert (
        result_body(execute_tool(first, {"action": "read"}))["self"] == "first"
    )
    assert (
        result_body(execute_tool(second, {"action": "read"}))["self"]
        == "second"
    )
    assert "self" not in channel.read()
    assert first.responses_definition() == second.responses_definition()


def test_transcripts_without_sender_kind_remain_readable(tmp_path):
    path = tmp_path / "airc.jsonl"
    original = {
        "id": 1,
        "sender": "user",
        "text": "historical message",
        "created_at": "2026-09-20T00:00:00+00:00",
        "mentions": [],
        "unresolved_mentions": [],
    }
    path.write_text(json.dumps(original) + "\n", encoding="utf-8")
    channel = AircChannel(path, max_message_chars=1000, read_limit=2)
    try:
        assert channel.read()["messages"] == [original]
        channel.register("user", kind="agent").post("new message")
    finally:
        channel.close()
    restored = AircChannel(path, max_message_chars=1000, read_limit=2)
    try:
        assert restored.read()["messages"][0] == original
        assert restored.read()["messages"][1]["sender_kind"] == "agent"
    finally:
        restored.close()
