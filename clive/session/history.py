import json
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from clive.constants import ALREADY_STREAMED

log = logging.getLogger(__name__)

_RESTART_HISTORY_FILE = ".restart-history.json"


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
    history, prefix_log, item, fragment, *, read_baselines=(), row_id=None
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
    if row_id is not None:
        return history.append(
            item, read_baselines=read_baselines, row_id=row_id
        )
    if read_baselines:
        return history.append(item, read_baselines=read_baselines)
    return history.append(item)


def write_jsonl(stream, value):
    record = f"{json.dumps(value, separators=(',', ':'))}\n"
    stream.write(record)
    stream.flush()
    try:
        file_name = stream.name
    except AttributeError:
        file_name = "<memory>"
    log.debug(
        "JSONL record written file=%s bytes=%d",
        file_name,
        len(record.encode("utf-8")),
    )


def require_same_provider(previous, requested, *, owner):
    if previous is not None and previous != requested:
        message = (
            f"cannot switch provider for {owner} from {previous!r} to "
            f"{requested!r}; keep provider {previous!r} for this conversation "
            "or start a separate session with the requested provider"
        )
        raise ValueError(message)


def save_restart_history(session_directory, provider, input_history):
    history_path = session_directory / _RESTART_HISTORY_FILE
    record = {"history": input_history.values(), "provider": provider}
    with TemporaryDirectory(dir=session_directory) as staging:
        temporary = Path(staging) / _RESTART_HISTORY_FILE
        temporary.write_text(json.dumps(record), encoding="utf-8")
        temporary.replace(history_path)


def restore_restart_history(
    session_directory, input_history, *, expected_provider=None
):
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
    provider = record.get("provider")
    if expected_provider is not None:
        require_same_provider(
            provider, expected_provider, owner="the restarted session"
        )
    input_history.replace(values)
    history_path.unlink()
    return provider if isinstance(provider, str) else None
