import json
import threading

from clive.session.compaction import _keep_index
from clive.session.compaction import BackgroundCompaction
from clive.session.history import write_jsonl


class SummaryModel:
    def __init__(self, started, release):
        self._started = started
        self._release = release

    def stream_response(self, _input_items, cancel=None):
        del cancel
        def response():
            self._started.set()
            if not self._release.wait(timeout=1):
                message = "summary was not released"
                raise TimeoutError(message)
            text = "<response>summary</response>"
            yield text
            return {
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {"type": "output_text", "text": text}
                        ],
                    }
                ]
            }

        return response()


def test_background_compaction_preserves_interactions_after_snapshot(tmp_path):
    path = tmp_path / "conversation.jsonl"
    snapshot = [
        {"role": "user", "content": [{"type": "input_text", "text": "old"}]},
        {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "answer"}],
        },
    ]
    suffix = {
        "role": "user",
        "content": [{"type": "input_text", "text": "while compacting"}],
    }
    started = threading.Event()
    release = threading.Event()

    with path.open("w+", encoding="utf-8") as log:
        for item in snapshot:
            write_jsonl(log, item)
        conversation = list(snapshot)
        compaction = BackgroundCompaction(
            SummaryModel(started, release), log, target_tokens=1
        )

        assert compaction.start(conversation, snapshot, input_tokens=2)
        assert started.wait(timeout=1)
        conversation.append(suffix)
        write_jsonl(log, suffix)
        release.set()

        result = None
        for _ in range(100):
            result = compaction.install(conversation)
            if result is not None:
                break
            threading.Event().wait(timeout=0.01)

    assert result is not None and "archive" in result
    assert conversation[-1] == suffix
    assert conversation[0]["role"] == "developer"
    assert "summary" in json.dumps(conversation[0])
    assert json.loads(path.read_text().splitlines()[-1]) == suffix
    archive = tmp_path / "conversation.0001.jsonl"
    assert json.loads(archive.read_text().splitlines()[-1]) == suffix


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
        snapshot, snapshot, input_tokens=0, target_tokens=12000
    )

    assert keep_index == len(old_turn)
