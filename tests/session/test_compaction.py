import json
import os
import stat
import threading

import pytest

from clive.constants import COMPACTION_SUMMARY_PREFIX
from clive.providers.client import Provider
from clive.providers.http import Cancellation
from clive.session.compaction import _chunk_end
from clive.session.compaction import _keep_index
from clive.session.compaction import _summary_prompt
from clive.session.compaction import BackgroundCompaction
from clive.session.compaction import CompactionWork
from clive.session.compaction import estimate_tokens
from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.loop import AiSession
from clive.worker_thread import Shutdown


class SummaryModel:
    context_window = 10000000
    output_token_limit = None

    def __init__(self, started, release, text="summary"):
        self._started = started
        self._release = release
        self._text = text
        self.summarized = None

    def compaction_client(self):
        return self

    def close(self):
        pass

    def stream_response(self, input_items, cancel=None):
        del cancel
        self.summarized = input_items

        def response():
            self._started.set()
            if not self._release.wait(timeout=1):
                message = "summary was not released"
                raise TimeoutError(message)
            text = self._text
            yield {"type": "text", "text": text}
            yield {"type": "content_end"}
            return {
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": text}],
                    }
                ]
            }

        return response()


class CancellableSummaryModel:
    context_window = 10000000
    output_token_limit = None

    def __init__(self):
        self.started = threading.Event()
        self.cancelled = threading.Event()

    def compaction_client(self):
        return self

    def close(self):
        pass

    def stream_response(self, _input_items, cancel=None):
        def response():
            self.started.set()
            assert cancel is not None
            while not cancel.is_cancelled:
                threading.Event().wait(timeout=0.01)
            self.cancelled.set()
            yield from ()
            message = "summary cancelled"
            raise RuntimeError(message)

        return response()


class SequentialSummaryModel:
    context_window = 10000000
    output_token_limit = None

    def __init__(self, replies):
        self._replies = iter(replies)

    def compaction_client(self):
        return self

    def close(self):
        pass

    def stream_response(self, _input_items, cancel=None):
        del cancel
        reply = next(self._replies)
        if isinstance(reply, Exception):
            raise reply
        yield from ()
        return {
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": reply}],
                }
            ]
        }


class CancellingSummaryModel(SequentialSummaryModel):
    def stream_response(self, _input_items, cancel=None):
        reply = yield from super().stream_response(_input_items, cancel)
        assert cancel is not None
        cancel.cancel()
        return reply


class RejectFinalRewriteStore(HistoryStore):
    def rewrite(self, compacted, through):
        if len(compacted) == 1:
            message = "journal rewrite refused"
            raise OSError(message)
        return super().rewrite(compacted, through)


def _history(tmp_path, items=(), *, legacy=False):
    path = tmp_path / "conversation.jsonl"
    if legacy:
        path.write_text("".join(f"{json.dumps(item)}\n" for item in items))
        return ConversationHistory(HistoryStore(path))
    history = ConversationHistory(HistoryStore(path))
    for item in items:
        history.append(item)
    return history


def _compaction(model, history, **overrides):
    if model is None:
        model = SequentialSummaryModel([])
    shutdown = overrides.pop("shutdown", None)
    settings = {
        "target_tokens": 128,
        "trigger_tokens": 2,
        "max_chunk_tokens": 1_000_000,
        "output_reserve_tokens": 0,
        "input_reserve_tokens": 0,
        "shutdown_timeout": 1,
    }
    settings.update(overrides)
    return BackgroundCompaction(
        model,
        history,
        settings,
        Shutdown() if shutdown is None else shutdown,
        settings["shutdown_timeout"],
    )


def _drain(compaction, timeout=1):
    for _ in range(int(timeout * 100)):
        result = compaction.install(Cancellation())
        if result is not None:
            return result
        threading.Event().wait(timeout=0.01)
    return None


def test_background_compaction_preserves_interactions_after_snapshot(tmp_path):
    snapshot = [
        {"role": "user", "content": [{"type": "input_text", "text": "old"}]},
        {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "answer " * 100}],
        },
    ]
    suffix = {
        "role": "user",
        "content": [{"type": "input_text", "text": "while compacting"}],
    }
    started = threading.Event()
    release = threading.Event()
    history = _history(tmp_path, snapshot)
    model = SummaryModel(started, release)
    compaction = _compaction(model, history)

    assert compaction.start(snapshot, input_tokens=2, runtime_items=())
    assert started.wait(timeout=1)
    history.append(suffix)
    release.set()
    result = _drain(compaction)

    assert result is not None and "error" not in result
    assert model.summarized is not None
    assert result["before_tokens"] == estimate_tokens([*snapshot, suffix])
    items = history.items()
    assert items[-1] == suffix
    assert history.compaction_entries()[0].kind == "summary"
    history.close()
    assert _history(tmp_path).items() == items
    compaction.close()


def test_completed_compaction_blocks_another_until_install(tmp_path):
    conversation = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "answer " * 100},
    ]
    started = threading.Event()
    release = threading.Event()
    history = _history(tmp_path, conversation)
    compaction = _compaction(SummaryModel(started, release), history)

    assert compaction.start(conversation, input_tokens=2, runtime_items=())
    assert started.wait(timeout=1)
    release.set()
    work = compaction._work
    assert work is not None and work.wait(timeout=1)

    assert not compaction.start(conversation, input_tokens=2, runtime_items=())
    cancelled = Cancellation()
    cancelled.cancel()
    assert compaction.install(cancelled) == {"error": "compaction cancelled"}
    assert history.items() == tuple(conversation)
    assert compaction.install(Cancellation()) is not None
    worker = compaction._worker
    # Nothing but the summary is left, so there is now no head to
    # compact until the conversation grows again.
    assert not compaction.start(
        history.items(), input_tokens=2, runtime_items=()
    )
    history.append({"role": "user", "content": "next"})
    assert compaction.start(history.items(), input_tokens=2, runtime_items=())
    assert compaction._worker is worker
    release.set()
    compaction.close()


def test_pending_activity_ends_before_the_result_is_installed(tmp_path):
    conversation = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "answer " * 100},
    ]
    started = threading.Event()
    release = threading.Event()
    history = _history(tmp_path, conversation)
    compaction = _compaction(SummaryModel(started, release), history)
    try:
        assert not compaction.has_pending()
        assert compaction.start(conversation, input_tokens=2, runtime_items=())
        assert started.wait(timeout=1)
        assert compaction.has_pending()
        release.set()
        work = compaction._work
        assert work is not None and work.wait(timeout=1)
        assert not compaction.has_pending()
        assert compaction.install(Cancellation()) is not None
        assert not compaction.has_pending()
    finally:
        release.set()
        compaction.close()
        history.close()


@pytest.mark.parametrize("close_root", [False, True], ids=["component", "root"])
def test_close_cancels_active_work_and_prevents_restart(tmp_path, close_root):
    conversation = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "answer"},
    ]
    history = _history(tmp_path, conversation)
    model = CancellableSummaryModel()
    shutdown = Shutdown()
    compaction = _compaction(model, history, shutdown=shutdown)

    assert compaction.start(conversation, input_tokens=2, runtime_items=())
    assert model.started.wait(timeout=1)
    if close_root:
        shutdown.close()
    else:
        compaction.close()

    assert model.cancelled.is_set()
    assert compaction.install(Cancellation()) == {"error": "summary cancelled"}
    if not close_root:
        assert list(history.items()) == conversation
    assert not compaction.start(conversation, input_tokens=2, runtime_items=())
    if not close_root:
        assert compaction.compact(
            conversation,
            input_tokens=2,
            runtime_items=(),
            cancel=Cancellation(),
        ) == {"error": "compaction is closed"}


def test_root_shutdown_retries_after_component_close_timeout(tmp_path):
    conversation = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "answer"},
    ]
    started = threading.Event()
    release = threading.Event()
    history = _history(tmp_path, conversation)
    shutdown = Shutdown()
    compaction = _compaction(
        SummaryModel(started, release),
        history,
        shutdown=shutdown,
        shutdown_timeout=0.1,
    )

    assert compaction.start(conversation, input_tokens=2, runtime_items=())
    assert started.wait(timeout=1)
    worker = compaction._worker
    compaction.close()
    assert worker.is_alive()

    release.set()
    shutdown.close()
    assert worker.wait_finished(timeout=0)


def test_request_dequeued_after_stop_is_dropped_without_a_failure(tmp_path):
    conversation = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "answer"},
    ]
    started = threading.Event()
    release = threading.Event()
    history = _history(tmp_path, conversation)
    shutdown = Shutdown()
    compaction = _compaction(
        SummaryModel(started, release), history, shutdown=shutdown
    )

    assert compaction.start(conversation, input_tokens=2, runtime_items=())
    assert started.wait(timeout=1)
    worker = compaction._worker
    # start() admits one request at a time, so the only way a second
    # request can sit ahead of the stop sentinel is to queue it directly.
    worker._requests.put(CompactionWork({}))
    worker.stop()
    release.set()

    assert worker.wait_finished(timeout=1)
    assert shutdown.failures() == []


def test_compaction_retains_only_complete_recent_turns():
    old_turn = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "x" * 8000},
    ]
    recent_turn = [
        {"role": "user", "content": "recent"},
        {"type": "function_call", "name": "read"},
        {"type": "function_call_output", "output": "result"},
        {"role": "assistant", "content": "recent answer"},
    ]
    snapshot = [*old_turn, *recent_turn]

    keep_index = _keep_index(
        snapshot,
        snapshot,
        runtime_items=(),
        input_tokens=0,
        target_tokens=12000,
    )

    assert keep_index == len(old_turn)


def test_the_retained_tail_reserves_room_for_the_startup_instructions():
    """The startup instructions are prepended to every request rather
    than held in the context, so compacting cannot remove them and the
    tail it keeps has to leave room for them coming back."""
    items = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "x" * 8000},
        {"role": "user", "content": "recent"},
        {"role": "assistant", "content": "recent answer"},
    ]
    runtime_items = [{"role": "developer", "content": "s" * 8000}]
    request_items = [*runtime_items, *items]

    without = _keep_index(items, request_items, (), 0, 16000)
    reserved = _keep_index(items, request_items, runtime_items, 0, 16000)

    assert without == 0
    assert reserved == 2


def test_a_chunk_ends_on_a_user_message_so_turns_stay_whole():
    items = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "x" * 4000},
        {"type": "function_call_output", "output": "y" * 4000},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "answer"},
    ]

    end = _chunk_end(items, 0, len(items), max_chunk_tokens=500)

    assert end == 3
    assert items[end]["role"] == "user"


def test_manual_compaction_blocks_and_reports_before_and_after(tmp_path):
    conversation = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "answer " * 100},
    ]
    release = threading.Event()
    release.set()
    history = _history(tmp_path, conversation)
    compaction = _compaction(SummaryModel(threading.Event(), release), history)

    result = compaction.compact(
        conversation, input_tokens=2, runtime_items=(), cancel=Cancellation()
    )

    assert "error" not in result
    assert result["before_items"] == 2
    assert result["after_items"] == 1
    assert result["before_tokens"] > 0
    assert 0 < result["after_tokens"] < result["before_tokens"]
    assert history.compaction_entries()[0].kind == "summary"


@pytest.mark.parametrize("mode", ["manual", "automatic", "background"])
def test_compaction_reports_installed_history_when_directory_sync_fails(
    tmp_path, monkeypatch, mode
):
    items = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "answer " * 100},
    ]
    history = _history(tmp_path, items)
    model = SequentialSummaryModel(["summary"])
    compaction = _compaction(model, history)
    tokens = estimate_tokens(items)
    fsync = os.fsync

    def cannot_sync_directory(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            message = "directory sync failed"
            raise OSError(message)
        fsync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", cannot_sync_directory)
        if mode == "manual":
            result = compaction.compact(
                items, tokens, (), cancel=Cancellation()
            )
        elif mode == "automatic":
            result = compaction.compact_if_needed(
                items, tokens, (), Cancellation()
            )
        else:
            assert compaction.start(items, tokens, ())
            result = _drain(compaction)

    assert result is not None
    assert "directory sync failed" in result["error"]
    assert result["before_items"] == len(items)
    assert result["before_tokens"] == tokens
    assert result["after_items"] == len(history.items()) == 1
    assert result["after_tokens"] == estimate_tokens(history.items())
    assert history.items() == (result["summary"],)
    assert result["summary"] == history.items()[0]
    assert history.compaction_entries()[0].kind == "summary"
    compaction.close()
    history.close()
    restored = _history(tmp_path)
    assert restored.items() == (result["summary"],)
    restored.close()


def test_compaction_pins_durable_tool_retention(tmp_path):
    durable = {
        "role": "developer",
        "content": [
            {
                "type": "input_text",
                "text": '<clive retention="durable">kept fact</clive>',
            }
        ],
    }
    conversation = [
        {"role": "user", "content": "old"},
        durable,
        {"role": "assistant", "content": "answer " * 100},
    ]
    release = threading.Event()
    release.set()
    history = _history(tmp_path, conversation, legacy=True)
    compaction = _compaction(SummaryModel(threading.Event(), release), history)

    result = compaction.compact(
        conversation, input_tokens=2, runtime_items=(), cancel=Cancellation()
    )

    assert "error" not in result
    assert durable in history.items()


def test_summary_marker_in_a_new_message_does_not_become_control_state(
    tmp_path,
):
    path = tmp_path / "conversation.jsonl"
    history = _history(tmp_path)
    item = {
        "role": "user",
        "content": [
            {
                "type": "input_text",
                "text": f"{COMPACTION_SUMMARY_PREFIX} example",
            }
        ],
    }
    history.append(item)
    history.close()

    restored = ConversationHistory(HistoryStore(path))
    try:
        assert restored.items() == (item,)
        assert restored.compaction_generation() == []
    finally:
        restored.close()


def test_compaction_folds_existing_summaries_and_old_history(tmp_path):
    release = threading.Event()
    release.set()
    summaries = [
        {
            "role": "developer",
            "content": [
                {
                    "type": "input_text",
                    "text": (
                        f"{COMPACTION_SUMMARY_PREFIX}\nsummary {index}</clive>"
                    ),
                }
            ],
        }
        for index in range(5)
    ]
    history = _history(
        tmp_path,
        [
            *summaries,
            {"role": "user", "content": "old history " + "x" * 300000},
            {"role": "assistant", "content": "old answer"},
            {"role": "user", "content": "recent"},
        ],
        legacy=True,
    )
    model = SummaryModel(threading.Event(), release)
    compaction = _compaction(
        model, history, target_tokens=128, max_chunk_tokens=60000
    )

    result = compaction.compact(
        history.items(),
        input_tokens=estimate_tokens(history.items()),
        runtime_items=(),
        cancel=Cancellation(),
    )

    assert "error" not in result
    summarized = json.dumps(model.summarized)
    assert "summary 0" in summarized
    assert "old history" in summarized
    items = history.items()
    assert len(history.compaction_generation()) == 1
    assert items[-1] == {"role": "user", "content": "recent"}


@pytest.mark.parametrize(
    ("items", "expected"),
    [([], 1), (["Hello world!"], 7), (["x" * 8000], 2002)],
    ids=["empty", "short-phrase", "repeated-subwords"],
)
def test_estimate_tokens_regex_accuracy(items, expected):
    assert estimate_tokens(items) == expected


def test_estimate_tokens_for_mixed_code():
    code_snippet = "def add(x, y=10):\n    return x + y\n"
    tokens = estimate_tokens([code_snippet])
    assert 15 <= tokens <= 25


def _turn(text, answer_size=200):
    return [
        {"role": "user", "content": text},
        {"role": "assistant", "content": "a" * answer_size},
    ]


def _chunk_tokens(items):
    return estimate_tokens([_summary_prompt(items)])


def test_a_chunk_stops_at_the_last_boundary_within_the_limit():
    items = [
        item for text in ("first", "second", "third") for item in _turn(text)
    ]
    two_turns = _chunk_tokens(items[:4])
    three_turns = _chunk_tokens(items[:6])
    assert two_turns < three_turns

    end = _chunk_end(items, 0, len(items), max_chunk_tokens=three_turns - 1)

    assert end == 4
    assert items[end]["role"] == "user"
    assert _chunk_tokens(items[:end]) <= three_turns - 1


def test_a_chunk_stops_one_turn_short_of_crossing_the_limit():
    items = [
        item for text in ("first", "second", "third") for item in _turn(text)
    ]
    two_turns = _chunk_tokens(items[:4])

    below = _chunk_end(items, 0, len(items), max_chunk_tokens=two_turns - 1)
    at = _chunk_end(items, 0, len(items), max_chunk_tokens=two_turns)

    assert below == 2
    assert at == 4
    assert _chunk_tokens(items[:at]) == two_turns


def test_one_turn_larger_than_the_limit_becomes_its_own_chunk():
    items = [*_turn("first", answer_size=8000), *_turn("second")]
    limit = 10
    assert _chunk_tokens(items[:2]) > limit

    end = _chunk_end(items, 0, len(items), max_chunk_tokens=limit)

    assert end == 2
    assert items[end]["role"] == "user"


def test_a_chunk_never_runs_past_the_retained_tail():
    items = [
        item for text in ("first", "second", "third") for item in _turn(text)
    ]

    end = _chunk_end(items, 0, 3, max_chunk_tokens=1_000_000)

    assert end == 3


def test_manual_and_automatic_compaction_plan_the_same_chunk(tmp_path):
    items = [
        item for text in ("first", "second", "third") for item in _turn(text)
    ]
    history = _history(tmp_path, items)
    compaction = _compaction(
        None, history, max_chunk_tokens=_chunk_tokens(items[:4])
    )

    limits = compaction._limits()
    automatic = compaction._plan((), limits.trigger_tokens, (), limits)
    manual = compaction._plan((), max(0, limits.trigger_tokens), (), limits)

    assert automatic is not None
    assert (automatic["start"], automatic["end"]) == (
        manual["start"],
        manual["end"],
    )
    assert _chunk_tokens(
        automatic["items"][automatic["start"] : automatic["end"]]
    ) <= _chunk_tokens(items[:4])


@pytest.mark.parametrize("summary_count", [1, 5])
def test_existing_summaries_include_the_next_complete_oversized_turn(
    tmp_path, summary_count
):
    summaries = [
        {
            "role": "developer",
            "content": [
                {
                    "type": "input_text",
                    "text": f"{COMPACTION_SUMMARY_PREFIX}\nold {index}</clive>",
                }
            ],
        }
        for index in range(summary_count)
    ]
    items = [
        *summaries,
        *_turn("old request", answer_size=8000),
        {"type": "function_call", "call_id": "old-call", "name": "read"},
        {
            "type": "function_call_output",
            "call_id": "old-call",
            "output": "old result",
        },
        *_turn("recent"),
    ]
    history = _history(tmp_path, items)
    compaction = _compaction(
        None, history, max_chunk_tokens=_chunk_tokens(summaries) + 1
    )

    plan = compaction._plan(
        items, input_tokens=2, runtime_items=(), limits=compaction._limits()
    )

    assert plan is not None
    assert plan["items"][plan["start"] : plan["end"]] == tuple(items[:-2])
    compaction.close()
    history.close()


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("pinned", [False, True])
def test_nonreducing_compaction_preserves_the_live_context_and_journal(
    tmp_path, automatic, pinned
):
    conversation = _turn("old", answer_size=800)
    if pinned:
        conversation.insert(
            1,
            {
                "role": "developer",
                "content": [
                    {
                        "type": "input_text",
                        "text": (
                            '<clive retention="durable">'
                            + "kept fact " * 400
                            + "</clive>"
                        ),
                    }
                ],
            },
        )
    release = threading.Event()
    release.set()
    history = _history(tmp_path, conversation, legacy=pinned)
    model = SummaryModel(threading.Event(), release, text="expanded " * 100)
    compaction = _compaction(model, history)
    before = history.snapshot()
    journal = tmp_path / "conversation.jsonl"
    before_bytes = journal.read_bytes()

    if automatic:
        assert compaction.start(conversation, input_tokens=2, runtime_items=())
        work = compaction._work
        assert work is not None and work.wait(timeout=1)
        result = compaction.install(Cancellation())
    else:
        result = compaction.compact(
            conversation,
            input_tokens=2,
            runtime_items=(),
            cancel=Cancellation(),
        )

    assert result is not None and "error" in result
    assert "did not reduce" in result["error"]
    assert history.snapshot() == before
    assert journal.read_bytes() == before_bytes
    compaction.close()
    history.close()


def test_compaction_measures_retention_edits_before_installation(tmp_path):
    conversation = _turn("old", answer_size=8000)
    started = threading.Event()
    release = threading.Event()
    history = _history(tmp_path, conversation)
    compaction = _compaction(SummaryModel(started, release), history)
    assert compaction.start(conversation, input_tokens=2, runtime_items=())
    assert started.wait(timeout=1)
    history.edit(history.row_ids()[1], {"role": "assistant", "content": "tiny"})
    history.append({"role": "user", "content": "new input " * 1000})
    before = history.snapshot()
    journal = tmp_path / "conversation.jsonl"
    before_bytes = journal.read_bytes()
    release.set()
    work = compaction._work
    assert work is not None and work.wait(timeout=1)

    result = compaction.install(Cancellation())

    assert result is not None and "error" in result
    assert history.snapshot() == before
    assert journal.read_bytes() == before_bytes
    compaction.close()
    history.close()


def test_compaction_preserves_edits_outside_the_planned_chunk(tmp_path):
    old_turn = _turn("old", answer_size=8000)
    output = {
        "type": "function_call_output",
        "call_id": "recent-call",
        "output": "retained result",
    }
    conversation = [*old_turn, *_turn("recent"), output]
    started = threading.Event()
    release = threading.Event()
    history = _history(tmp_path, conversation)
    compaction = _compaction(
        SummaryModel(started, release),
        history,
        max_chunk_tokens=_chunk_tokens(old_turn),
    )
    assert compaction.start(conversation, input_tokens=2, runtime_items=())
    assert started.wait(timeout=1)
    edited = {**output, "output": "retention summary"}
    history.edit(history.row_ids()[-1], edited)
    before_tokens = estimate_tokens(history.items())
    release.set()
    work = compaction._work
    assert work is not None and work.wait(timeout=1)

    result = compaction.install(Cancellation())

    assert result is not None and "error" not in result
    assert result["before_tokens"] == before_tokens
    assert result["after_tokens"] < before_tokens
    assert history.items()[-1] == edited
    items = history.items()
    compaction.close()
    history.close()
    restored = _history(tmp_path)
    assert restored.items() == items
    restored.close()


def test_manual_compaction_continues_until_the_target_is_reached(tmp_path):
    items = [
        item
        for text in ("first", "second", "third", "fourth")
        for item in _turn(text, answer_size=4000)
    ]
    history = _history(tmp_path, items)
    release = threading.Event()
    release.set()
    compaction = _compaction(
        SummaryModel(threading.Event(), release),
        history,
        target_tokens=128,
        max_chunk_tokens=_chunk_tokens(items[:2]),
    )

    result = compaction.compact(
        items,
        input_tokens=estimate_tokens(items),
        runtime_items=(),
        cancel=Cancellation(),
    )

    assert "error" not in result
    assert result["before_tokens"] == estimate_tokens(items)
    assert result["after_tokens"] == estimate_tokens(history.items())
    assert result["after_tokens"] <= 128
    compaction.close()
    history.close()


@pytest.mark.parametrize("runtime_in_request", [False, True])
def test_manual_compaction_reserves_fixed_request_overhead(
    tmp_path, runtime_in_request
):
    items = [
        item
        for text in ("first", "second", "third")
        for item in _turn(text, answer_size=4000)
    ]
    runtime = [{"role": "developer", "content": "runtime rule " * 10}]
    request = [*runtime, *items] if runtime_in_request else items
    overhead = 300
    reported_tokens = estimate_tokens(request) + overhead
    if not runtime_in_request:
        reported_tokens += estimate_tokens(runtime)
    target = overhead + estimate_tokens(runtime) + 128
    history = _history(tmp_path, items)
    release = threading.Event()
    release.set()
    compaction = _compaction(
        SummaryModel(threading.Event(), release),
        history,
        target_tokens=target,
        trigger_tokens=100000,
        max_chunk_tokens=_chunk_tokens(items[:2]),
    )

    result = compaction.compact(
        request,
        input_tokens=reported_tokens,
        runtime_items=runtime,
        cancel=Cancellation(),
    )

    assert "error" not in result
    assert result["estimated_input_tokens"] == (
        estimate_tokens(history.items()) + overhead + estimate_tokens(runtime)
    )
    assert result["estimated_input_tokens"] <= target
    compaction.close()
    history.close()


def test_manual_compaction_reports_partial_reduction_on_later_failure(tmp_path):
    items = [*_turn("first", 4000), *_turn("second", 4000)]
    history = _history(tmp_path, items)
    model = SequentialSummaryModel(["summary", RuntimeError("summary failed")])
    compaction = _compaction(
        model,
        history,
        target_tokens=128,
        max_chunk_tokens=_chunk_tokens(items[:2]),
    )

    result = compaction.compact(
        items,
        input_tokens=estimate_tokens(items),
        runtime_items=(),
        cancel=Cancellation(),
    )

    assert "summary failed" in result["error"]
    assert result["before_tokens"] == estimate_tokens(items)
    assert result["after_tokens"] == estimate_tokens(history.items())
    assert 128 < result["after_tokens"] < result["before_tokens"]
    assert history.compaction_entries()[0].kind == "summary"
    compaction.close()
    history.close()


def test_manual_compaction_continues_after_pending_background_work(tmp_path):
    items = [*_turn("first", 4000), *_turn("second", 4000)]
    history = _history(tmp_path, items)
    release = threading.Event()
    release.set()
    compaction = _compaction(
        SummaryModel(threading.Event(), release),
        history,
        target_tokens=128,
        max_chunk_tokens=_chunk_tokens(items[:2]),
    )
    assert compaction.start(items, estimate_tokens(items), ())
    work = compaction._work
    assert work is not None and work.wait(timeout=1)

    result = compaction.compact(
        items, estimate_tokens(items), (), cancel=Cancellation()
    )

    assert "error" not in result
    assert result["after_tokens"] <= 128
    assert result["before_tokens"] == estimate_tokens(items)
    compaction.close()
    history.close()


def test_manual_cancellation_preserves_completed_reductions(tmp_path):
    items = [*_turn("first", 4000), *_turn("second", 4000)]
    history = _history(tmp_path, items)
    model = SequentialSummaryModel(["summary"])
    compaction = _compaction(
        model, history, max_chunk_tokens=_chunk_tokens(items[:2])
    )
    cancel = Cancellation()
    notices = []

    def progress(text):
        notices.append(text)
        cancel.cancel()

    result = compaction.compact(
        items, estimate_tokens(items), (), cancel, progress
    )

    assert "cancelled" in result["error"]
    assert notices
    assert result["after_tokens"] == estimate_tokens(history.items())
    assert 128 < result["after_tokens"] < result["before_tokens"]
    compaction.close()
    history.close()


def test_manual_compaction_cancels_pending_background_work(tmp_path):
    items = _turn("old", 4000)
    history = _history(tmp_path, items)
    model = CancellableSummaryModel()
    compaction = _compaction(model, history)
    assert compaction.start(items, estimate_tokens(items), ())
    assert model.started.wait(timeout=1)
    cancel = Cancellation()
    cancel.cancel()

    result = compaction.compact(items, estimate_tokens(items), (), cancel)

    assert "cancelled" in result["error"]
    assert model.cancelled.is_set()
    assert history.items() == tuple(items)
    assert compaction.install(Cancellation()) is None
    compaction.close()
    history.close()


def test_manual_compaction_within_target_keeps_history_unchanged(tmp_path):
    items = _turn("small", 1)
    history = _history(tmp_path, items)
    compaction = _compaction(None, history)

    result = compaction.compact(
        items, estimate_tokens(items), (), cancel=Cancellation()
    )

    assert "error" not in result
    assert "summary" not in result
    assert result["before_tokens"] == result["after_tokens"]
    assert history.items() == tuple(items)
    compaction.close()
    history.close()


def test_manual_compaction_reports_unattainable_fixed_overhead(tmp_path):
    items = _turn("old", 4000)
    history = _history(tmp_path, items)
    compaction = _compaction(None, history)

    result = compaction.compact(
        items, estimate_tokens(items) + 1024, (), cancel=Cancellation()
    )

    assert "fixed request overhead" in result["error"]
    assert result["estimated_input_tokens"] > result["target_tokens"]
    assert history.items() == tuple(items)
    compaction.close()
    history.close()


def test_cancelled_summary_response_does_not_replace_history(tmp_path):
    items = _turn("old", 4000)
    history = _history(tmp_path, items)
    compaction = _compaction(CancellingSummaryModel(["summary"]), history)

    result = compaction.compact(
        items, estimate_tokens(items), (), cancel=Cancellation()
    )

    assert "cancelled" in result["error"]
    assert history.items() == tuple(items)
    assert result["before_tokens"] == result["after_tokens"]
    compaction.close()
    history.close()


def test_rewrite_failure_preserves_earlier_manual_compaction(tmp_path):
    items = [*_turn("first", 4000), *_turn("second", 4000)]
    history = ConversationHistory(
        RejectFinalRewriteStore(tmp_path / "conversation.jsonl")
    )
    for item in items:
        history.append(item)
    compaction = _compaction(
        SequentialSummaryModel(["summary", "summary"]),
        history,
        max_chunk_tokens=_chunk_tokens(items[:2]),
    )

    result = compaction.compact(
        items, estimate_tokens(items), (), cancel=Cancellation()
    )

    assert "journal rewrite refused" in result["error"]
    assert result["before_tokens"] == estimate_tokens(items)
    assert result["after_tokens"] == estimate_tokens(history.items())
    assert 128 < result["after_tokens"] < result["before_tokens"]
    assert history.compaction_entries()[0].kind == "summary"
    compaction.close()
    history.close()
    restored = _history(tmp_path)
    assert restored.items()[0] == result["summary"]
    restored.close()


@pytest.mark.parametrize("length", [0, 1, 3, 4, 5, 4096])
def test_reasoning_estimate_uses_payload_length_instead_of_ciphertext_tokens(
    length,
):
    visible = {
        "type": "reasoning",
        "summary": [{"type": "summary_text", "text": "Visible reasoning."}],
    }
    encrypted = {**visible, "encrypted_content": ("a1-_" * 1024)[:length]}

    assert estimate_tokens([encrypted]) == (
        estimate_tokens([visible]) + (length + 3) // 4
    )


def test_reasoning_estimate_is_independent_of_ciphertext_character_pattern():
    plain = {"type": "reasoning", "summary": []}
    repeated = {**plain, "encrypted_content": "a" * 4096}
    varied = {**plain, "encrypted_content": "a1-_" * 1024}

    assert estimate_tokens([varied]) == estimate_tokens([repeated])


def test_summary_request_keeps_readable_reasoning_and_tool_facts(tmp_path):
    encrypted = "a1-_" * 4000
    reasoning = {
        "type": "reasoning",
        "encrypted_content": encrypted,
        "summary": [{"type": "summary_text", "text": "reasoning-fact-marker"}],
    }
    items = [
        {"role": "user", "content": "earlier task"},
        reasoning,
        {"type": "function_call", "call_id": "old", "name": "read"},
        {
            "type": "function_call_output",
            "call_id": "old",
            "output": "tool-fact-marker",
        },
    ]
    history = _history(tmp_path, items)
    release = threading.Event()
    release.set()
    model = SummaryModel(threading.Event(), release)
    compaction = _compaction(model, history)

    result = compaction.compact(
        items, estimate_tokens(items), (), cancel=Cancellation()
    )

    assert "error" not in result
    assert model.summarized is not None
    prompt = model.summarized[0]["content"][0]["text"]
    assert "reasoning-fact-marker" in prompt
    assert "tool-fact-marker" in prompt
    assert encrypted not in prompt
    assert reasoning["encrypted_content"] == encrypted
    compaction.close()
    history.close()


def test_summary_request_omits_signatures_and_keeps_visible_thinking():
    block = {
        "type": "thinking",
        "thinking": "visible-anthropic-fact",
        "signature": "opaque-anthropic-signature",
    }
    reasoning = {
        "type": "reasoning",
        "summary": [{"type": "summary_text", "text": block["thinking"]}],
        "anthropic_content": [block],
    }

    prompt = _summary_prompt([reasoning])["content"][0]["text"]

    assert "visible-anthropic-fact" in prompt
    assert "opaque-anthropic-signature" not in prompt
    assert reasoning["anthropic_content"] == [block]


def test_summary_chunk_budget_counts_readable_input_not_encrypted_history():
    reasoning = {
        "type": "reasoning",
        "encrypted_content": "a1-_" * 40000,
        "summary": [{"type": "summary_text", "text": "visible thought"}],
    }
    items = [
        {"role": "user", "content": "first"},
        reasoning,
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "second"},
        reasoning,
        {"role": "assistant", "content": "second answer"},
        *_turn("third", answer_size=8000),
    ]

    end = _chunk_end(items, 0, len(items), max_chunk_tokens=1000)

    assert items[:end] == items[:6]
    assert items[end]["content"] == "third"


def test_compaction_calibrates_encrypted_reasoning_against_reported_input(
    tmp_path,
):
    def reasoning_turn(label):
        return [
            {"role": "user", "content": f"user-{label} " + ("q" * 400)},
            {
                "type": "reasoning",
                "encrypted_content": "a1-_" * 2000,
                "summary": [{"type": "summary_text", "text": f"think-{label}"}],
            },
            {"role": "assistant", "content": f"reply-{label} " + ("r" * 400)},
        ]

    items = [
        item
        for label in ("one", "two", "three", "four")
        for item in reasoning_turn(label)
    ]
    runtime = [{"role": "developer", "content": "s" * 800}]
    request_items = [*runtime, *items]
    readable_items = [
        {
            key: value
            for key, value in item.items()
            if key != "encrypted_content"
        }
        for item in items
    ]
    readable_only = [*runtime, *readable_items]
    reported_input = estimate_tokens(readable_only) + 400
    assert reported_input < estimate_tokens(request_items)

    history = _history(tmp_path, items)
    release = threading.Event()
    release.set()
    target = reported_input - 300
    compaction = _compaction(
        SummaryModel(threading.Event(), release),
        history,
        target_tokens=target,
        max_chunk_tokens=_chunk_tokens(items[:3]),
    )

    result = compaction.compact(
        request_items,
        input_tokens=reported_input,
        runtime_items=runtime,
        cancel=Cancellation(),
    )

    assert "error" not in result
    assert result["before_tokens"] == estimate_tokens(readable_items) + 400
    assert result["before_tokens"] < estimate_tokens(items)
    assert result["estimated_input_tokens"] <= target
    assert len(history.items()) > 1
    compaction.close()
    history.close()


def test_ai_session_compaction_uses_isolated_client_and_cache_key(
    session_owner, tmp_path
):
    built = []

    class FakeImplementation:
        supports_cache_upgrade = False
        provider = "codex"
        supports_tools = True
        supports_ephemeral_tail = False
        auth = None
        output_token_limit = None

        def __init__(self, model, prompt_cache_key):
            self.model = model
            self.reasoning_effort = "medium"
            self.prompt_cache_key = prompt_cache_key
            self.requests = 0
            self.closed = False

        def set_model(self, model):
            self.model = model

        def set_reasoning_effort(self, effort):
            self.reasoning_effort = effort

        def close(self):
            self.closed = True

        def stream_response(self, _input_items, **_options):
            self.requests += 1
            yield from ()
            return {
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "summary"}],
                    }
                ]
            }

    def build(model, _system_prompt, prompt_cache_key):
        impl = FakeImplementation(model or "gpt-6.1-sol", prompt_cache_key)
        built.append(impl)
        return impl

    provider = Provider(
        build,
        lambda: ("gpt-6.1-sol",),
        prompt_cache_key="session-main",
        context_window=lambda _provider, _model: 400_000,
        effort_options=lambda _model: (),
    )
    items = _turn("old", 4000)
    history = _history(tmp_path, items)
    shutdown = Shutdown()
    with provider.client(system_prompt="sys") as foreground:
        ai = AiSession(
            "primary",
            foreground,
            history,
            primary=True,
            shutdown=shutdown,
            compaction_config={
                "target_tokens": 128,
                "trigger_tokens": 2,
                "max_chunk_tokens": 100_000,
                "output_reserve_tokens": 0,
                "input_reserve_tokens": 0,
            },
            compaction_shutdown_timeout=1,
            owner=session_owner,
        )
        result = ai.compact_now((), cancel=Cancellation())
        ai.close()

    assert "error" not in result
    assert len(built) == 2
    assert built[0].prompt_cache_key == "session-main"
    assert built[0].requests == 0
    assert built[1].prompt_cache_key == "session-main-compaction"
    assert built[1].requests == 1
    assert built[1].closed is True
    history.close()
    shutdown.close()
