import threading

from clive.providers.http import RequestCancelled
from clive.session.exchange import PreparedExchange
from clive.session.history import message_item
from clive.session.loop import AiSession
from clive.session.loop import CacheUpgrader
from clive.session.loop import SessionTimeouts
from clive.worker_thread import Shutdown


class FakeModel:
    supports_tools = True

    def __init__(self, provider="anthropic", model="claude-3-5-sonnet"):
        self.provider = provider
        self.supports_cache_upgrade = provider == "anthropic"
        self.model = model
        self.calls = []
        self.probe_event = threading.Event()
        self.release_event = threading.Event()
        self.raise_error = None

    def set_reasoning_effort(self, effort):
        self.reasoning_effort = effort

    def stream_response(
        self,
        input_items,
        tools=None,
        cancel=None,
        *,
        instructions=None,
        response_format=None,
        max_tokens=None,
        cache_ttl=None,
        ephemeral_tail=0,
    ):
        self.calls.append({
            "input_items": list(input_items),
            "tools": list(tools) if tools else None,
            "cancel": cancel,
            "instructions": instructions,
            "response_format": response_format,
            "max_tokens": max_tokens,
            "cache_ttl": cache_ttl,
            "ephemeral_tail": ephemeral_tail,
        })
        self.probe_event.set()
        if self.raise_error is not None:
            raise self.raise_error
        self.release_event.wait(timeout=1)
        if cancel is not None and cancel.is_cancelled:
            raise RequestCancelled
        yield {"type": "text", "text": "token"}
        yield {"type": "content_end"}


def remembered_exchange(ai):
    exchange = PreparedExchange(
        ai.model_client, [message_item("user", "hello")]
    )
    ai.record_exchange(exchange, None, ())


def test_cache_upgrader_probes_anthropic_after_idle_timeout(
    session_owner, history
):
    model = FakeModel(provider="anthropic")
    model.release_event.set()
    ai = AiSession("primary", model, history, primary=True, owner=session_owner)
    request_items = (message_item("user", "hello"),)
    tools = ({"name": "tool1", "parameters": {}},)
    exchange = PreparedExchange(
        model,
        request_items,
        tools=tools,
        instructions="<clive>instruction report</clive>",
        ephemeral_tail=1,
    )
    ai.record_exchange(exchange, None, ())

    upgrader = CacheUpgrader(
        [ai], SessionTimeouts(cache_upgrade_seconds=0.01), Shutdown()
    )
    try:
        upgrader.arm()
        assert model.probe_event.wait(timeout=1)
        assert len(model.calls) == 1
        call = model.calls[0]
        assert call["max_tokens"] == 1
        assert call["cache_ttl"] == "1h"
        assert call["instructions"] == "<clive>instruction report</clive>"
        assert call["ephemeral_tail"] == 1
        assert call["input_items"] == list(request_items)
        assert call["tools"] == list(tools)
    finally:
        upgrader.close()


def test_cache_upgrader_disarms_before_timeout(session_owner, history):
    model = FakeModel(provider="anthropic")
    ai = AiSession("primary", model, history, primary=True, owner=session_owner)
    remembered_exchange(ai)

    upgrader = CacheUpgrader(
        [ai], SessionTimeouts(cache_upgrade_seconds=0.2), Shutdown()
    )
    try:
        upgrader.arm()
        upgrader.disarm()
        assert not model.probe_event.wait(timeout=0.25)
        assert len(model.calls) == 0
    finally:
        upgrader.close()


def test_cache_upgrader_ignores_a_callback_from_a_previous_arm(
    session_owner, history
):
    model = FakeModel()
    model.release_event.set()
    ai = AiSession("primary", model, history, primary=True, owner=session_owner)
    remembered_exchange(ai)
    upgrader = CacheUpgrader(
        [ai], SessionTimeouts(cache_upgrade_seconds=60), Shutdown()
    )
    try:
        upgrader.arm()
        old_timer = upgrader._timer
        assert old_timer is not None
        upgrader.arm()
        old_timer.function(*old_timer.args)
        assert model.calls == []
    finally:
        upgrader.close()


def test_cache_upgrader_cancels_in_flight_probe_when_disarmed(
    session_owner, history
):
    model = FakeModel(provider="anthropic")
    ai = AiSession("primary", model, history, primary=True, owner=session_owner)
    remembered_exchange(ai)

    upgrader = CacheUpgrader(
        [ai], SessionTimeouts(cache_upgrade_seconds=0.01), Shutdown()
    )
    try:
        upgrader.arm()
        assert model.probe_event.wait(timeout=1)
        assert len(model.calls) == 1
        cancel = model.calls[0]["cancel"]
        assert cancel is not None
        assert not cancel.is_cancelled
        upgrader.disarm()
        assert cancel.is_cancelled
        model.release_event.set()
    finally:
        upgrader.close()


def test_cache_upgrader_skips_non_anthropic_provider(session_owner, history):
    model = FakeModel(provider="codex")
    ai = AiSession("primary", model, history, primary=True, owner=session_owner)
    remembered_exchange(ai)

    upgrader = CacheUpgrader(
        [ai], SessionTimeouts(cache_upgrade_seconds=0.01), Shutdown()
    )
    try:
        upgrader.arm()
        assert not model.probe_event.wait(timeout=0.05)
        assert len(model.calls) == 0
    finally:
        upgrader.close()


def test_cache_upgrader_uses_capability_not_provider_identifier(
    session_owner, history
):
    model = FakeModel(provider="configured-messages")
    model.supports_cache_upgrade = True
    model.release_event.set()
    ai = AiSession("primary", model, history, primary=True, owner=session_owner)
    remembered_exchange(ai)
    upgrader = CacheUpgrader(
        [ai], SessionTimeouts(cache_upgrade_seconds=0.01), Shutdown()
    )
    try:
        upgrader.arm()
        assert model.probe_event.wait(timeout=1)
    finally:
        upgrader.close()


def test_cache_upgrader_skips_when_last_request_items_is_none(
    session_owner, history
):
    model = FakeModel(provider="anthropic")
    ai = AiSession("primary", model, history, primary=True, owner=session_owner)
    assert ai.last_measurement() == (None, None)

    upgrader = CacheUpgrader(
        [ai], SessionTimeouts(cache_upgrade_seconds=0.01), Shutdown()
    )
    try:
        upgrader.arm()
        assert not model.probe_event.wait(timeout=0.05)
        assert len(model.calls) == 0
    finally:
        upgrader.close()


def test_cache_upgrader_handles_probe_failure_cleanly(session_owner, history):
    model = FakeModel(provider="anthropic")
    model.raise_error = RuntimeError("network connection lost")
    ai = AiSession("primary", model, history, primary=True, owner=session_owner)
    remembered_exchange(ai)

    upgrader = CacheUpgrader(
        [ai], SessionTimeouts(cache_upgrade_seconds=0.01), Shutdown()
    )
    try:
        upgrader.arm()
        assert model.probe_event.wait(timeout=1)
        assert len(model.calls) == 1
    finally:
        upgrader.close()


def test_activity_excludes_the_timer_and_tracks_only_the_probe(
    session_owner, history
):
    model = FakeModel(provider="anthropic")
    ai = AiSession("primary", model, history, primary=True, owner=session_owner)
    remembered_exchange(ai)
    upgrader = CacheUpgrader(
        [ai], SessionTimeouts(cache_upgrade_seconds=60), Shutdown()
    )
    assert not upgrader.has_pending()
    upgrader.arm()
    assert not upgrader.has_pending()
    # Trigger the timer callback directly without waiting for wall-clock time.
    with upgrader._lock:
        timer = upgrader._timer
    assert timer is not None
    timer.cancel()
    probe = threading.Thread(target=timer.function, args=timer.args)
    try:
        probe.start()
        assert model.probe_event.wait(timeout=1)
        assert upgrader.has_pending()
        model.release_event.set()
        probe.join(timeout=1)
        assert not probe.is_alive()
        assert not upgrader.has_pending()
    finally:
        model.release_event.set()
        upgrader.close()
        probe.join(timeout=1)


def test_effort_change_invalidates_the_cache_probe_request(
    session_owner, history
):
    model = FakeModel()
    ai = AiSession("primary", model, history, primary=True, owner=session_owner)
    remembered_exchange(ai)
    ai.set_reasoning_effort("high")
    assert ai.last_measurement() == (None, None)
