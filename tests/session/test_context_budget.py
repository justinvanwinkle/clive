import threading
from contextlib import closing

import pytest

from clive.app import _create_model_client
from clive.configuration import load_config
from clive.providers.http import Cancellation
from clive.session.compaction import _summary_prompt
from clive.session.compaction import CompactionLimits
from clive.session.compaction import estimate_tokens
from clive.session.exchange import PreparedExchange
from clive.session.history import message_item
from clive.session.loop import AiSession
from clive.worker_thread import Shutdown


class Model:
    provider = "test"
    output_token_limit = None

    def __init__(self):
        self.model = "small"

    @property
    def context_window(self):
        return {"small": 131072, "large": 1048576}[self.model]

    def set_model(self, model):
        self.model = model

    def compaction_client(self):
        return self

    def close(self):
        pass


def settings():
    return {
        "target_tokens": 150000,
        "trigger_tokens": 400000,
        "max_chunk_tokens": 120000,
        "output_reserve_tokens": 16384,
        "input_reserve_tokens": 16384,
    }


@pytest.mark.parametrize(
    ("window", "trigger", "target", "chunk"),
    [(131072, 98304, 81920, 98304), (1048576, 400000, 150000, 120000)],
)
def test_model_window_bounds_compaction_limits(window, trigger, target, chunk):
    limits = CompactionLimits(window, settings())

    assert limits.trigger_tokens == trigger
    assert limits.target_tokens == target
    assert limits.max_chunk_tokens == chunk
    assert limits.input_ceiling == window - 32768


def test_known_request_output_cap_increases_reserved_headroom(
    session_owner, history
):
    class CappedModel(Model):
        output_token_limit = 64000

    limits = CompactionLimits(131072, settings(), 64000)
    assert limits.trigger_tokens == 50688
    with (
        Shutdown() as shutdown,
        closing(
            AiSession(
                "primary",
                CappedModel(),
                history,
                primary=True,
                shutdown=shutdown,
                compaction_config=settings(),
                compaction_shutdown_timeout=1,
                owner=session_owner,
            )
        ) as ai,
    ):
        assert (
            ai.compact_now((), cancel=Cancellation())["target_tokens"] == 34304
        )


def test_model_window_without_room_for_reserves_fails():
    with pytest.raises(ValueError, match="reserves"):
        CompactionLimits(32768, settings())


def test_manual_compaction_target_follows_model_switch(session_owner, history):
    with (
        Shutdown() as shutdown,
        closing(
            AiSession(
                "primary",
                Model(),
                history,
                primary=True,
                shutdown=shutdown,
                compaction_config=settings(),
                compaction_shutdown_timeout=1,
                owner=session_owner,
            )
        ) as ai,
    ):
        assert (
            ai.compact_now((), cancel=Cancellation())["target_tokens"] == 81920
        )
        ai.set_model("large")
        assert (
            ai.compact_now((), cancel=Cancellation())["target_tokens"] == 150000
        )


def test_configured_model_window_reaches_session_budget(
    session_owner, tmp_path, history
):
    path = tmp_path / "clive.toml"
    path.write_text(
        'provider = "local"\n'
        '[providers.local]\nprotocol = "openai-responses"\n'
        'endpoint = "http://127.0.0.1:1/v1/responses"\n'
        'model = "small"\napi_key = "test-key"\n'
        '[models]\ncatalog_url = "https://127.0.0.1:1/catalog"\n'
        "[models.context_windows]\n"
        '"local/small" = 131072\n"local/large" = 1048576\n'
    )
    with (
        load_config(
            path, workspace=tmp_path, include_instructions=False
        ) as cfg,
        Shutdown() as shutdown,
        _create_model_client(
            cfg,
            provider="local",
            model="small",
            prompt_cache_key=None,
            recorder=None,
            owner=session_owner,
        ) as client,
        closing(
            AiSession(
                "primary",
                client,
                history,
                primary=True,
                shutdown=shutdown,
                compaction_config=cfg.compaction.as_dict(),
                compaction_shutdown_timeout=1,
                owner=session_owner,
            )
        ) as ai,
    ):
        assert (
            ai.compact_now((), cancel=Cancellation())["target_tokens"] == 81920
        )
        ai.set_model("large")
        assert (
            ai.compact_now((), cancel=Cancellation())["target_tokens"] == 150000
        )


def test_automatic_compaction_uses_model_threshold(session_owner, history):
    class SummaryModel(Model):
        def stream_response(self, _items, cancel=None):
            del cancel
            yield from ()
            return {
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {"type": "output_text", "text": "Earlier work."}
                        ],
                    }
                ]
            }

    history.append(message_item("user", "old request"))
    history.append(message_item("assistant", "old work " * 20000))
    with (
        Shutdown() as shutdown,
        closing(
            AiSession(
                "primary",
                SummaryModel(),
                history,
                primary=True,
                shutdown=shutdown,
                compaction_config=settings(),
                compaction_shutdown_timeout=1,
                owner=session_owner,
            )
        ) as ai,
    ):
        exchange = PreparedExchange(ai.model_client, history.items())
        assert not ai.record_exchange(exchange, 98303, ())
        assert ai.record_exchange(exchange, 98304, ())
        assert ai.compaction._work.wait(1)
        result = ai.install_compaction(Cancellation())
        assert "error" not in result
        assert history.compaction_entries()[0].kind == "summary"


def test_rejected_model_keeps_compaction_usable(session_owner, history):
    class RejectingModel(Model):
        def set_model(self, model):
            if model == "invalid":
                message = "invalid model"
                raise ValueError(message)
            super().set_model(model)

    with (
        Shutdown() as shutdown,
        closing(
            AiSession(
                "primary",
                RejectingModel(),
                history,
                primary=True,
                shutdown=shutdown,
                compaction_config=settings(),
                compaction_shutdown_timeout=1,
                owner=session_owner,
            )
        ) as ai,
    ):
        with pytest.raises(ValueError, match="invalid model"):
            ai.set_model("invalid")
        assert ai.model_client.model == "small"
        assert (
            ai.compact_now((), cancel=Cancellation())["target_tokens"] == 81920
        )


def test_model_switch_cancels_old_summary_without_installing_it(
    session_owner, history
):
    class BlockingModel(Model):
        def __init__(self):
            super().__init__()
            self.started = threading.Event()
            self.finished = threading.Event()

        def stream_response(self, _items, cancel=None):
            yield from ()
            self.started.set()
            try:
                assert cancel is not None
                assert cancel.wait(1)
                message = "summary cancelled"
                raise RuntimeError(message)
            finally:
                self.finished.set()

    model = BlockingModel()
    history.append(message_item("user", "old request"))
    history.append(message_item("assistant", "old work " * 20000))
    before = history.snapshot()
    with (
        Shutdown() as shutdown,
        closing(
            AiSession(
                "primary",
                model,
                history,
                primary=True,
                shutdown=shutdown,
                compaction_config=settings(),
                compaction_shutdown_timeout=1,
                owner=session_owner,
            )
        ) as ai,
    ):
        exchange = PreparedExchange(ai.model_client, history.items())
        assert ai.record_exchange(exchange, 98304, ())
        assert model.started.wait(1)
        ai.set_model("large")
        assert model.finished.wait(1)
        assert ai.install_compaction(Cancellation()) is None
        assert history.snapshot() == before
        assert (
            ai.compact_now((), cancel=Cancellation())["target_tokens"] == 150000
        )


def test_oversized_turn_reports_budget_error_without_changing_history(
    session_owner, history
):
    # Whole turns stay intact, even when a single turn exceeds the chunk cap.
    history.append(message_item("user", "x" * 400000))
    summary_tokens = estimate_tokens([_summary_prompt(history.items())])
    # The prompt fits only if the additional-input reserve is discarded.
    assert 98304 < summary_tokens <= 114688
    before = history.snapshot()
    with (
        Shutdown() as shutdown,
        closing(
            AiSession(
                "primary",
                Model(),
                history,
                primary=True,
                shutdown=shutdown,
                compaction_config=settings(),
                compaction_shutdown_timeout=1,
                owner=session_owner,
            )
        ) as ai,
    ):
        with pytest.raises(ValueError, match=r"summary request.*context"):
            ai.record_exchange(
                PreparedExchange(ai.model_client, history.items()), 120000, ()
            )
        assert history.snapshot() == before
