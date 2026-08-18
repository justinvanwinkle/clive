import json
import logging
import queue
import threading
from xml.sax.saxutils import escape

from clive.constants import COMPACTION_PROMPT
from clive.constants import COMPACTION_RETAINED_MULTIPLIER
from clive.constants import COMPACTION_SUMMARY_RESERVE_TOKENS
from clive.constants import COMPACTION_TRIGGER_MULTIPLIER
from clive.constants import TOKEN_ESTIMATE_CHARACTERS
from clive.providers.http import Cancellation
from clive.session.history import message_item
from clive.session.history import roll_conversation


class BackgroundCompaction:
    """Generate summaries off-thread and install them between turns."""

    def __init__(self, model_client, conversation_log, target_tokens):
        self._model_client = model_client
        self._conversation_log = conversation_log
        self._target_tokens = target_tokens
        self._results = queue.Queue()
        self._lock = threading.Lock()
        self._thread = None
        self._cancel = None

    def start(self, conversation, request_items, input_tokens):
        trigger = self._target_tokens * COMPACTION_TRIGGER_MULTIPLIER
        if input_tokens < trigger:
            return False
        with self._lock:
            if self._thread is not None:
                return False
            snapshot = tuple(conversation)
            keep_index = _keep_index(
                snapshot,
                request_items,
                input_tokens,
                self._target_tokens,
            )
            if keep_index <= 0:
                return False
            cancel = Cancellation()
            self._cancel = cancel
            thread = threading.Thread(
                target=self._run,
                args=(snapshot, keep_index, cancel),
                name="conversation-compaction",
                daemon=True,
            )
            self._thread = thread
            thread.start()
        logging.getLogger(__name__).info(
            "compaction started input_tokens=%d snapshot_items=%d "
            "retained_from=%d",
            input_tokens,
            len(snapshot),
            keep_index,
        )
        return True

    def install(self, conversation):
        try:
            result = self._results.get_nowait()
        except queue.Empty:
            return None
        snapshot, keep_index, summary_item, error = result
        if error is not None:
            logging.getLogger(__name__).error("compaction failed: %s", error)
            return {"error": error}
        if tuple(conversation[: len(snapshot)]) != snapshot:
            return {"error": "conversation changed before compaction install"}
        compacted = [
            summary_item,
            *snapshot[keep_index:],
            *conversation[len(snapshot) :],
        ]
        archive = roll_conversation(self._conversation_log, compacted)
        conversation[:] = compacted
        logging.getLogger(__name__).info(
            "compaction installed archive=%s compacted_items=%d",
            archive,
            len(compacted),
        )
        return {"archive": archive, "summary": summary_item}

    def close(self):
        with self._lock:
            thread = self._thread
            cancel = self._cancel
        if thread is None:
            return
        assert cancel is not None
        logging.getLogger(__name__).info("cancelling active compaction")
        cancel.cancel()
        thread.join()

    def _run(self, snapshot, keep_index, cancel):
        error = None
        summary_item = None
        try:
            summary = _generate_summary(
                self._model_client, snapshot[:keep_index], cancel
            )
            text = f"<clive>Compacted conversation context:\n{summary}</clive>"
            summary_item = message_item("developer", text)
        except BaseException as caught:
            error = str(caught)
        self._results.put((snapshot, keep_index, summary_item, error))
        with self._lock:
            self._thread = None
            self._cancel = None


def estimate_tokens(items):
    characters = len(json.dumps(items, separators=(",", ":")))
    return (characters + TOKEN_ESTIMATE_CHARACTERS - 1) // (
        TOKEN_ESTIMATE_CHARACTERS
    )


def _keep_index(snapshot, request_items, input_tokens, target_tokens):
    fixed_tokens = max(0, input_tokens - estimate_tokens(request_items))
    retained_budget = max(
        0,
        int(target_tokens * COMPACTION_RETAINED_MULTIPLIER)
        - fixed_tokens
        - COMPACTION_SUMMARY_RESERVE_TOKENS,
    )
    retained_tokens = 0
    keep_index = len(snapshot)
    for index in range(len(snapshot) - 1, -1, -1):
        item_tokens = estimate_tokens([snapshot[index]])
        if retained_tokens + item_tokens > retained_budget:
            break
        retained_tokens += item_tokens
        if snapshot[index].get("role") == "user":
            keep_index = index
    return keep_index


def _generate_summary(model_client, items, cancel):
    serialized = json.dumps(items, indent=2)
    prompt = f"{COMPACTION_PROMPT}\n\n{serialized}"
    response = model_client.stream_response(
        [message_item("user", f"<user>{escape(prompt)}</user>")],
        cancel=cancel,
    )
    while True:
        try:
            next(response)
        except StopIteration as stopped:
            completed = stopped.value
            break
    texts = []
    for item in completed["output"]:
        if item.get("type") != "message":
            continue
        for part in item.get("content", ()):
            if part.get("type") == "output_text":
                texts.append(part["text"])
    if not texts:
        message = "compaction returned no summary text"
        raise RuntimeError(message)
    return "\n".join(texts)
