import io
import threading
from contextlib import closing

import pytest

from clive.session.exchange import PreparedExchange
from clive.session.history import message_item
from clive.session.loop import _handle_model_command
from clive.session.loop import AiSession
from clive.worker_thread import Shutdown


class Model:
    supports_tools = True
    context_window = 1048576
    output_token_limit = None

    def __init__(self, provider, model):
        self.provider = provider
        self.model = model
        self.closed = False

    def set_model(self, model):
        self.model = model

    def compaction_client(self):
        return self

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.closed = True


@pytest.mark.parametrize("target", ["next", "anthropic/next"])
def test_same_provider_model_change_preserves_history_and_owners(
    session_owner, history, target
):
    original = Model("anthropic", "opus")
    history.append(message_item("user", "remember this"))
    history.append({"type": "reasoning", "encrypted_content": "opaque state"})
    before = history.snapshot()
    tools = object()
    children = object()
    with closing(
        AiSession(
            "primary",
            original,
            history,
            primary=True,
            tool_client=tools,
            subagent_resources=children,
            owner=session_owner,
        )
    ) as ai:
        ai.set_model(target)
        assert ai.model_client is original
        assert original.model == "next"
        assert history.snapshot() == before
        assert ai.tool_client is tools
        assert ai.subagent_resources is children


@pytest.mark.parametrize("value", ["/astra", "codex/"])
def test_invalid_qualified_target_preserves_client(
    session_owner, history, value
):
    original = Model("anthropic", "opus")
    with closing(
        AiSession(
            "primary", original, history, primary=True, owner=session_owner
        )
    ) as ai:
        with pytest.raises(ValueError):
            ai.set_model(value)
        assert ai.model_client is original


def test_model_alias_switches_within_provider_and_preserves_history(
    session_owner, history
):
    original = Model("codex", "gpt-5.6-sol")
    history.append(message_item("user", "remember this"))
    before = history.snapshot()
    with closing(
        AiSession(
            "primary",
            original,
            history,
            primary=True,
            model_aliases={"astra": "codex/gpt-6-astra"},
            owner=session_owner,
        )
    ) as ai:
        ai.set_model("astra")
        assert original.model == "gpt-6-astra"
        assert history.snapshot() == before


def test_model_alias_rejects_cross_provider_without_changing_client(
    session_owner, history
):
    original = Model("codex", "gpt-6-astra")
    with closing(
        AiSession(
            "primary",
            original,
            history,
            primary=True,
            model_aliases={"opus": "anthropic/claude-opus-5"},
            owner=session_owner,
        )
    ) as ai:
        with pytest.raises(ValueError, match="cannot switch provider"):
            ai.set_model("opus")
        assert original.model == "gpt-6-astra"


def test_rejected_model_command_reports_provider_lock_and_keeps_prompt_usable(
    session_owner, history
):
    original = Model("anthropic", "opus")
    image = {"type": "input_image", "image_url": "data:image/png;base64,YQ=="}
    history.append({"role": "user", "content": [image]})
    history.append({
        "type": "function_call",
        "call_id": "pending",
        "name": "read",
        "arguments": "{}",
    })
    before = history.snapshot()
    output = io.StringIO()
    with closing(
        AiSession(
            "primary", original, history, primary=True, owner=session_owner
        )
    ) as ai:
        assert (
            _handle_model_command(
                ["/model", "codex/astra"], ai, color=False, output=output
            )
            is None
        )
        assert "cannot switch provider" in output.getvalue()
        assert history.snapshot() == before
        assert ai.model_client is original
        ai.set_model("anthropic/next")
        assert original.model == "next"


class SummaryModel(Model):
    def __init__(self):
        super().__init__("anthropic", "opus")
        self.started = threading.Event()
        self.finished = threading.Event()

    def stream_response(self, _items, cancel=None, *, instructions=None):
        del instructions
        self.started.set()
        try:
            assert cancel is not None
            assert cancel.wait(2)
            yield {"type": "text", "text": "cancelled"}
            yield {"type": "content_end"}
        finally:
            self.finished.set()


def test_rejected_provider_change_leaves_active_compaction_owned_by_session(
    session_owner, history
):
    original = SummaryModel()
    history.append(message_item("user", "old question"))
    history.append(message_item("assistant", "old answer"))
    before = history.snapshot()
    with (
        Shutdown() as shutdown,
        closing(
            AiSession(
                "primary",
                original,
                history,
                primary=True,
                shutdown=shutdown,
                compaction_config={
                    "target_tokens": 1,
                    "trigger_tokens": 2,
                    "output_reserve_tokens": 0,
                    "input_reserve_tokens": 0,
                    "max_chunk_tokens": 1000,
                },
                compaction_shutdown_timeout=1,
                owner=session_owner,
            )
        ) as ai,
    ):
        compaction = ai.compaction
        assert ai.record_exchange(
            PreparedExchange(ai.model_client, history.items()), 100, ()
        )
        assert original.started.wait(1)
        with pytest.raises(ValueError, match="cannot switch provider"):
            ai.set_model("codex/astra")
        assert ai.compaction is compaction
        assert not original.finished.is_set()
        assert history.snapshot() == before
    assert original.finished.is_set()
