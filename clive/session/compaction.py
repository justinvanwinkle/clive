import json
import logging
import queue
import threading
from itertools import takewhile
from typing import override
from xml.sax.saxutils import escape

from clive.constants import COMPACTION_PROMPT
from clive.constants import COMPACTION_RETAINED_MULTIPLIER
from clive.constants import COMPACTION_SUMMARY_PREFIX
from clive.constants import COMPACTION_SUMMARY_RESERVE_TOKENS
from clive.constants import ENCRYPTED_REASONING_CHARS_PER_TOKEN
from clive.providers.http import Cancellation
from clive.providers.stream import check_cancelled
from clive.providers.stream import consume_stream
from clive.providers.stream import response_text_parts
from clive.session.history import message_item
from clive.tokens import estimate_text_tokens
from clive.worker_thread import InterruptibleThread

log = logging.getLogger(__name__)


class CompactionWork:
    def __init__(self, plan):
        self.plan = plan
        self.cancel = Cancellation()
        self.result = None
        self._finished = threading.Event()

    def finish(self, result):
        self.result = result
        self._finished.set()

    def wait(self, timeout):
        return self._finished.wait(timeout)

    def interrupt(self):
        self.cancel.cancel()


class CompactionWorker(InterruptibleThread):
    def __init__(self, model_client, shutdown, shutdown_timeout):
        super().__init__(
            "conversation-compaction",
            shutdown,
            shutdown_timeout_seconds=shutdown_timeout,
        )
        self._model_client = model_client
        self._requests = queue.Queue()

    def submit(self, work):
        if self.is_stopping():
            message = "compaction worker is stopping"
            raise ValueError(message)
        self._requests.put(work)

    @override
    def interrupt(self, resource):
        resource.cancel()

    @override
    def wake_waiters(self):
        self._requests.put(None)

    @override
    def work(self):
        while True:
            work = self._requests.get()
            if work is None:
                return
            try:
                scope = self.begin_work()
            except ValueError:
                # Stop ran before this request was dequeued. The sentinel
                # behind it would end the loop; end it here instead.
                return
            cancel = work.cancel
            try:
                with scope.blocking_on(cancel):
                    result = _make_result(self._model_client, work.plan, cancel)
            finally:
                self.end_work(scope)
            work.finish(result)


class CompactionLimits:
    def __init__(self, context_window, config, output_token_limit=None):
        output_reserve = config["output_reserve_tokens"]
        if output_token_limit is not None:
            output_reserve = max(output_reserve, output_token_limit)
        input_reserve = config["input_reserve_tokens"]
        available = context_window - output_reserve - input_reserve
        self.input_ceiling = available
        # Leave another input reserve after compaction so the next exchange
        # does not immediately reach the automatic trigger again.
        target = available - input_reserve
        if target <= 0:
            message = (
                f"model context window ({context_window} tokens) cannot fit "
                "the configured compaction output and input reserves"
            )
            raise ValueError(message)
        self.target_tokens = min(config["target_tokens"], target)
        self.trigger_tokens = min(config["trigger_tokens"], available)
        self.max_chunk_tokens = min(config["max_chunk_tokens"], available)


class BackgroundCompaction:
    """Summarize the head of a context off-thread and install it later.

    Each run compacts the oldest chunk rather than the whole context, so
    a summary request stays roughly one chunk in size however long the
    session runs. Existing summaries are included in the next summary,
    leaving one summary at the head instead of an accumulating chain.
    """

    def __init__(
        self, model_client, history, config, shutdown, shutdown_timeout
    ):
        if shutdown is None:
            message = "compaction requires a shutdown owner"
            raise ValueError(message)
        if shutdown_timeout is None:
            message = "compaction requires a shutdown timeout"
            raise ValueError(message)
        self._model_client = model_client
        self._history = history
        self._config = dict(config)
        self._shutdown_timeout = shutdown_timeout
        self._lock = threading.Lock()
        self._worker = CompactionWorker(
            model_client, shutdown, shutdown_timeout
        )
        self._work = None
        self._closed = False

    def start(self, request_items, input_tokens, runtime_items):
        limits = self._limits()
        if input_tokens < limits.trigger_tokens:
            return False
        with self._lock:
            if (
                self._closed
                or self._work is not None
                or self._worker.is_stopping()
            ):
                return False
            plan = self._plan(
                request_items, input_tokens, runtime_items, limits
            )
            if plan is None:
                return False
            try:
                self._worker.start()
            except ValueError:
                self._closed = True
                return False
            work = CompactionWork(plan)
            self._work = work
            try:
                self._worker.submit(work)
            except ValueError:
                self._work = None
                self._closed = True
                return False
        log.info(
            "compaction started input_tokens=%d chunk=%d:%d merge=%s",
            input_tokens,
            plan["start"],
            plan["end"],
            plan["merge"],
        )
        return True

    def install(self, cancel, scale=None):
        if cancel.is_cancelled:
            return {"error": "compaction cancelled"}
        completed = self._take_completed()
        if completed is None:
            return None
        work, result = completed
        if work.cancel.is_cancelled and result[2] is None:
            return {"error": "compaction cancelled"}
        return self._install_result(result, cancel, scale)

    def _take_completed(self):
        with self._lock:
            work = self._work
            if work is None or not work.wait(0):
                return None
            self._work = None
        assert work.result is not None
        return work, work.result

    def has_pending(self):
        with self._lock:
            return (
                self._work is not None
                and not self._work.wait(0)
                and not self._worker.wait_finished(0)
            )

    def compact(
        self, request_items, input_tokens, runtime_items, cancel, progress=None
    ):
        with self._lock:
            if self._closed:
                return {"error": "compaction is closed"}
        limits = self._limits()
        items = self._history.items()
        scale = _encrypted_scale(request_items, input_tokens)
        tokens = _calibrated_tokens(items, scale)
        fixed_tokens = _fixed_tokens(request_items, input_tokens, runtime_items)
        outcome = {
            "before_items": len(items),
            "after_items": len(items),
            "before_tokens": tokens,
            "after_tokens": tokens,
            "estimated_input_tokens": tokens + fixed_tokens,
            "target_tokens": limits.target_tokens,
        }
        pending = self._wait_and_install(cancel, scale)
        while True:
            if pending is not None:
                if "summary" in pending:
                    outcome["summary"] = pending["summary"]
                    outcome["after_items"] = pending["after_items"]
                    outcome["after_tokens"] = pending["after_tokens"]
                    outcome["estimated_input_tokens"] = (
                        pending["after_tokens"] + fixed_tokens
                    )
                if "error" in pending:
                    return {**outcome, "error": pending["error"]}
                if progress is not None:
                    progress(
                        "Compacting: estimated input tokens "
                        f"{outcome['estimated_input_tokens']}. "
                        f"Target: {limits.target_tokens}."
                    )
            if outcome["estimated_input_tokens"] <= limits.target_tokens:
                return outcome
            if cancel.is_cancelled:
                return {**outcome, "error": "compaction cancelled"}
            if fixed_tokens >= limits.target_tokens:
                return {
                    **outcome,
                    "error": (
                        f"fixed request overhead ({fixed_tokens} tokens) "
                        f"cannot fit the target ({limits.target_tokens} tokens)"
                    ),
                }
            plan = self._plan(
                request_items, input_tokens, runtime_items, limits
            )
            if plan is None:
                return {
                    **outcome,
                    "error": "no compactable history remains above the target",
                }
            result = _make_result(self._model_client, plan, cancel)
            if cancel.is_cancelled:
                return {**outcome, "error": "compaction cancelled"}
            pending = self._install_result(result, cancel, scale)

    def compact_if_needed(
        self, request_items, input_tokens, runtime_items, cancel
    ):
        limits = self._limits()
        if input_tokens < limits.trigger_tokens:
            return None
        with self._lock:
            if self._closed:
                return {"error": "compaction is closed"}
        plan = self._plan(request_items, input_tokens, runtime_items, limits)
        if plan is None:
            return None
        return self._install_result(
            _make_result(self._model_client, plan, cancel), cancel
        )

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._worker.stop()
        self._worker.close()
        self._model_client.close()

    def _limits(self):
        return CompactionLimits(
            self._model_client.context_window,
            self._config,
            self._model_client.output_token_limit,
        )

    def _plan(self, request_items, input_tokens, runtime_items, limits):
        entries = self._history.compaction_entries()
        items = tuple(entry.item for entry in entries)
        leading = sum(
            1 for _ in takewhile(lambda entry: entry.kind == "summary", entries)
        )
        scale = _encrypted_scale(request_items, input_tokens)
        keep = _keep_index(
            items,
            request_items,
            runtime_items,
            input_tokens,
            limits.target_tokens,
        )
        if keep <= leading:
            return None
        # Include the existing summaries so compaction leaves one summary
        # at the head and continues into the oldest history chunk.
        start = 0
        end = _chunk_end(items, start, keep, limits.max_chunk_tokens)
        if end <= 0:
            return None
        summary_tokens = estimate_tokens([_summary_prompt(items[start:end])])
        if summary_tokens > limits.input_ceiling:
            message = (
                f"summary request ({summary_tokens} estimated tokens) cannot "
                f"fit the model context input budget "
                f"({limits.input_ceiling} tokens) without splitting a turn"
            )
            raise ValueError(message)
        return {
            "items": items,
            "covered": frozenset(entry.row_id for entry in entries[start:end]),
            "start": start,
            "end": end,
            "merge": leading > 0,
            "scale": scale,
        }

    def _wait_and_install(self, cancel, scale=None):
        with self._lock:
            work = self._work
        if work is not None and not work.wait(0):
            with cancel.blocking_on(work):
                if not work.wait(self._shutdown_timeout):
                    return {"error": "compaction did not finish before timeout"}
            if cancel.is_cancelled and work.cancel.is_cancelled:
                self._take_completed()
                return {"error": "compaction cancelled"}
        return self.install(cancel, scale)

    def _install_result(self, result, cancel, scale=None):
        plan, summary_item, error = result
        if error is not None:
            log.error("compaction failed: %s", error)
            return {"error": error}
        if scale is None:
            scale = plan.get("scale", 1.0)

        def validate(before, candidate):
            before_tokens = _calibrated_tokens(before, scale)
            after_tokens = _calibrated_tokens(candidate, scale)
            if after_tokens >= before_tokens:
                return {
                    "error": (
                        "compaction did not reduce estimated context tokens "
                        f"({before_tokens} -> {after_tokens}). "
                        "Replacement not installed."
                    )
                }
            if cancel.is_cancelled:
                return {"error": "compaction cancelled"}
            return {
                "before_items": len(before),
                "after_items": len(candidate),
                "before_tokens": before_tokens,
                "after_tokens": after_tokens,
            }

        try:
            return self._history.install_summary(
                plan["covered"],
                summary_item,
                pin_retention=not plan["merge"],
                validate=validate,
            )
        except OSError as caught:
            log.exception("compaction journal rewrite failed")
            return {"error": f"compaction journal rewrite failed: {caught}"}


def _make_result(model_client, plan, cancel):
    error = None
    summary_item = None
    try:
        summary = _generate_summary(
            model_client, plan["items"][plan["start"] : plan["end"]], cancel
        )
        summary_item = message_item(
            "developer", f"{COMPACTION_SUMMARY_PREFIX}\n{summary}</clive>"
        )
    except BaseException as caught:
        error = str(caught)
    return plan, summary_item, error


def _token_parts(items):
    readable = []
    encrypted_tokens = 0
    for item in items:
        if isinstance(item, dict) and item.get("type") == "reasoning":
            encrypted = item.get("encrypted_content")
            if isinstance(encrypted, str):
                # Ciphertext has no linguistic token boundaries. Keep a
                # conservative length allowance, including envelope overhead.
                encrypted_tokens += (
                    len(encrypted) + ENCRYPTED_REASONING_CHARS_PER_TOKEN - 1
                ) // ENCRYPTED_REASONING_CHARS_PER_TOKEN
                item = dict(item)
                del item["encrypted_content"]
        readable.append(item)
    text = json.dumps(readable, separators=(",", ":"))
    return estimate_text_tokens(text), encrypted_tokens


def estimate_tokens(items):
    readable, encrypted = _token_parts(items)
    return readable + encrypted


def _encrypted_scale(request_items, input_tokens):
    readable, encrypted = _token_parts(request_items)
    if encrypted <= 0 or input_tokens < readable:
        return 1.0
    estimated = readable + encrypted
    if input_tokens >= estimated:
        return 1.0
    return (input_tokens - readable) / encrypted


def _calibrated_tokens(items, scale=1.0):
    readable, encrypted = _token_parts(items)
    if scale == 1.0 or encrypted == 0:
        return readable + encrypted
    return readable + round(encrypted * scale)


def _keep_index(
    items, request_items, runtime_items, input_tokens, target_tokens
):
    """Find where the retained tail must begin to reach the target."""
    fixed_tokens = _fixed_tokens(request_items, input_tokens, runtime_items)
    scale = _encrypted_scale(request_items, input_tokens)
    # The startup instructions are prepended to every request rather than
    # held in the context, so this compaction cannot remove them and the
    # retained tail has to leave room for them coming back.
    retained_budget = max(
        0,
        int(target_tokens * COMPACTION_RETAINED_MULTIPLIER)
        - fixed_tokens
        - COMPACTION_SUMMARY_RESERVE_TOKENS,
    )
    retained_tokens = 0
    keep_index = len(items)
    for index in range(len(items) - 1, -1, -1):
        item_tokens = _calibrated_tokens([items[index]], scale)
        if retained_tokens + item_tokens > retained_budget:
            break
        retained_tokens += item_tokens
        if items[index].get("role") == "user":
            keep_index = index
    return keep_index


def _fixed_tokens(request_items, input_tokens, runtime_items):
    fixed_tokens = max(0, input_tokens - estimate_tokens(request_items))
    included = [item for item in runtime_items if item in request_items]
    if included:
        fixed_tokens += estimate_tokens(included)
    # Instructions sent separately already contribute to reported overhead.
    # Reserve their known size without counting that same content twice.
    known_runtime = estimate_tokens(runtime_items) if runtime_items else 0
    return max(fixed_tokens, known_runtime)


def _chunk_end(items, start, keep, max_chunk_tokens):
    """Bound one chunk, ending it on a user message so turns stay whole.

    Both rules hold wherever they can: the chunk ends at the last user
    message that keeps it within `max_chunk_tokens`. A turn is never cut
    open to honor the maximum. Leading summaries stay with the first turn,
    so that combined chunk may exceed the maximum. Leaving the turn out
    instead would stall compaction on the summary forever.
    """
    first = None
    bounded = None
    has_user = False
    for end in range(start + 1, keep + 1):
        has_user = has_user or items[end - 1].get("role") == "user"
        if end < keep and (not has_user or items[end].get("role") != "user"):
            continue
        if first is None:
            first = end
        tokens = estimate_tokens([_summary_prompt(items[start:end])])
        if tokens > max_chunk_tokens:
            break
        bounded = end
    if bounded is not None:
        return bounded
    return keep if first is None else first


def _summary_prompt(items):
    readable = []
    for item in items:
        if item.get("type") == "reasoning":
            # Replay signatures and opaque state add no summary facts.
            if not item.get("summary") and not item.get("content"):
                continue
            item = dict(item)
            item.pop("encrypted_content", None)
            item.pop("anthropic_content", None)
        readable.append(item)
    serialized = json.dumps(readable, indent=2)
    prompt = f"{COMPACTION_PROMPT}\n\n{serialized}"
    return message_item("user", f"<user>{escape(prompt)}</user>")


def _generate_summary(model_client, items, cancel):
    response = model_client.stream_response(
        [_summary_prompt(items)], cancel=cancel
    )
    completed = consume_stream(response, check=lambda: check_cancelled(cancel))
    texts = list(response_text_parts(completed))
    if not texts:
        message = "compaction returned no summary text"
        raise RuntimeError(message)
    return "\n".join(texts)
