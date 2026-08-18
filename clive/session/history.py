import json
import logging
import os
import tempfile

from clive.constants import CONVERSATION_LOG_FILENAME

log = logging.getLogger(__name__)

_INPUT_HISTORY = []
_RESTART_HISTORY_FILE = ".restart-history.json"

# Marks an item whose fragment prefix.log already holds because the
# text was written to it delta by delta as the response streamed.
ALREADY_STREAMED = object()


def add_history(value):
    _INPUT_HISTORY.append(value)


def history_values():
    return tuple(_INPUT_HISTORY)


def restore_history(values):
    _INPUT_HISTORY[:] = values


def append_prefix(prefix_log, text):
    log.debug("transcript append bytes=%d", len(text.encode("utf-8")))
    prefix_log.seek(0, os.SEEK_END)
    prefix_log.write(text.encode("utf-8"))
    prefix_log.flush()


def append_prefix_fragment(prefix_log, fragment):
    append_prefix(prefix_log, f"{fragment}\n")


def message_item(role, text):
    return {"role": role, "content": [{"type": "input_text", "text": text}]}


def append_interaction(
    conversation_log, conversation, prefix_log, item, fragment
):
    """Record one conversation item and its transcript fragment.

    Nothing may reach a provider without appearing in `prefix.log`, so
    both records are written here rather than at two call sites that can
    drift apart. The transcript is written first: a crash between the
    two leaves a fragment with no item, which the contract allows, while
    the reverse would hide something that was sent.

    Pass ALREADY_STREAMED for an item whose text reached `prefix.log`
    while it streamed, which is how response and reasoning text arrives.
    """
    if fragment is not ALREADY_STREAMED:
        append_prefix_fragment(prefix_log, fragment)
    conversation.append(item)
    write_jsonl(conversation_log, item)
    log.debug(
        "conversation item appended kind=%s role=%s total_items=%d",
        item.get("type", "message"),
        item.get("role"),
        len(conversation),
    )


def write_jsonl(stream, value):
    record = f"{json.dumps(value, separators=(',', ':'))}\n"
    stream.write(record)
    stream.flush()
    log.debug(
        "JSONL record written file=%s bytes=%d",
        getattr(stream, "name", "<memory>"),
        len(record.encode("utf-8")),
    )


def load_conversation(conversation_path):
    with conversation_path.open(encoding="utf-8") as conversation_log:
        return [json.loads(line) for line in conversation_log if line.strip()]


def roll_conversation(conversation_log, items):
    """Archive the active wire context and replace it with `items`."""
    conversation_log.flush()
    path = os.fspath(conversation_log.name)
    stem, suffix = os.path.splitext(path)
    directory = os.path.dirname(path) or "."
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{os.path.basename(stem)}.", suffix=suffix, dir=directory
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as replacement:
            for item in items:
                replacement.write(
                    f"{json.dumps(item, separators=(',', ':'))}\n"
                )
            replacement.flush()
            os.fsync(replacement.fileno())
        archive = _archive_conversation(path, stem, suffix)
        os.replace(temporary, path)
        with open(path, "a", encoding="utf-8") as active_log:
            os.dup2(active_log.fileno(), conversation_log.fileno())
        conversation_log.seek(0, os.SEEK_END)
        return archive
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _archive_conversation(path, stem, suffix):
    sequence = 1
    while True:
        archive = f"{stem}.{sequence:04d}{suffix}"
        try:
            with open(archive, "xb") as archive_log:
                with open(path, "rb") as active_log:
                    archive_log.write(active_log.read())
                archive_log.flush()
                os.fsync(archive_log.fileno())
            break
        except FileExistsError:
            sequence += 1
    return archive


def retire_conversation(session_directory, previous_provider):
    conversation_path = session_directory / CONVERSATION_LOG_FILENAME
    if not conversation_path.is_file():
        return
    retired = session_directory / f"conversation.{previous_provider}.jsonl"
    os.replace(conversation_path, retired)


def save_restart_history(session_directory, provider):
    history_path = session_directory / _RESTART_HISTORY_FILE
    record = {"history": history_values(), "provider": provider}
    history_path.write_text(json.dumps(record), encoding="utf-8")


def restore_restart_history(session_directory):
    history_path = session_directory / _RESTART_HISTORY_FILE
    if not history_path.is_file():
        return None
    record = json.loads(history_path.read_text(encoding="utf-8"))
    values = record.get("history") if isinstance(record, dict) else None
    if not isinstance(values, list) or not all(
        isinstance(value, str) for value in values
    ):
        message = "invalid restart input history"
        raise ValueError(message)
    restore_history(values)
    history_path.unlink()
    provider = record.get("provider")
    return provider if isinstance(provider, str) else None
