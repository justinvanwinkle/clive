import json
import os

from clive.constants import CONVERSATION_LOG_FILENAME

_INPUT_HISTORY = []
_RESTART_HISTORY_FILE = ".restart-history.json"


def add_history(value):
    _INPUT_HISTORY.append(value)


def history_values():
    return tuple(_INPUT_HISTORY)


def restore_history(values):
    _INPUT_HISTORY[:] = values


def append_prefix(prefix_log, text):
    prefix_log.seek(0, os.SEEK_END)
    prefix_log.write(text.encode("utf-8"))
    prefix_log.flush()


def append_prefix_fragment(prefix_log, fragment):
    append_prefix(prefix_log, f"{fragment}\n")


def message_item(role, text):
    return {"role": role, "content": [{"type": "input_text", "text": text}]}


def append_conversation_item(conversation_log, conversation, item):
    conversation.append(item)
    write_jsonl(conversation_log, item)


def write_jsonl(log, value):
    log.write(f"{json.dumps(value, separators=(',', ':'))}\n")
    log.flush()


def load_conversation(conversation_path):
    with conversation_path.open(encoding="utf-8") as conversation_log:
        return [json.loads(line) for line in conversation_log if line.strip()]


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
