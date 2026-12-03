import io
import json

from clive.editing.undo import UndoManager
from clive.providers.http import Cancellation
from clive.session.conversation import ConversationHistory
from clive.session.journal import carried_row
from clive.session.journal import HistoryStore
from clive.session.loop import _record_tool_output
from clive.session.tool_retention import record_retention
from clive.session.tool_retention import RetentionTool
from clive.tools.arguments import split_tool_input
from clive.tools.mcp import CombinedToolClient
from clive.tools.result import ToolResult
from clive.tools.server import ToolClient
from tests.tool_server import execute_tool
from tests.tool_server import make_builtin_server
from tests.tool_server import work_for


def client(root):
    return ToolClient(make_builtin_server(root, UndoManager(root / "undo")))


def read(history, tools, root, key, *, record=True, **options):
    arguments = {
        "ops": [{"key": key, "op": "read", "path": "source.txt"}],
        "expect": {"expected_bytes": 100000},
        **options,
    }
    call = {
        "type": "function_call",
        "name": "fs",
        "call_id": key,
        "arguments": json.dumps(arguments),
    }
    history.append(call)
    result, _status, _elapsed = work_for(
        tools.find_entry("fs"),
        split_tool_input(root, history.read_context, **arguments),
        root,
        shutdown=None,
    ).run(Cancellation())
    if record:
        _record_tool_output(
            history,
            io.BytesIO(),
            call,
            result,
            root,
            color=False,
            pygments_style="native",
            path_display=None,
            arguments=arguments,
            output=io.StringIO(),
            tool=tools.find_tool("fs"),
            display=False,
        )
    return result.text


def test_read_baseline_reloads_and_is_not_shared_between_ais(tmp_path):
    (tmp_path / "source.txt").write_text("baseline\n")
    tools = client(tmp_path)
    path = tmp_path / "history.jsonl"
    first = ConversationHistory(HistoryStore(path))
    assert "baseline" in read(first, tools, tmp_path, "initial")
    assert "unchanged" in read(first, tools, tmp_path, "repeat")
    first.close()
    restored = ConversationHistory(HistoryStore(path))
    assert "unchanged" in read(restored, tools, tmp_path, "reloaded")
    other = ConversationHistory(HistoryStore(tmp_path / "other.jsonl"))
    assert "baseline" in read(other, tools, tmp_path, "other-ai")
    restored.close()
    other.close()


def test_unrecorded_reads_do_not_establish_a_baseline(tmp_path):
    (tmp_path / "source.txt").write_text("baseline\n")
    tools = client(tmp_path)
    history = ConversationHistory(HistoryStore(tmp_path / "history.jsonl"))
    read(history, tools, tmp_path, "unrecorded", record=False)
    assert "baseline" in read(history, tools, tmp_path, "recorded")
    assert "unchanged" in read(history, tools, tmp_path, "repeat")
    history.close()


def test_retention_and_compaction_remove_baseline_eligibility(tmp_path):
    source = tmp_path / "source.txt"
    source.write_text("old\n")
    tools = client(tmp_path)
    history = ConversationHistory(HistoryStore(tmp_path / "history.jsonl"))
    read(history, tools, tmp_path, "initial")
    source.write_text("new\n")
    assert "-old" in read(history, tools, tmp_path, "diff")
    retained = execute_tool(
        RetentionTool(history),
        {
            "call_id": "initial",
            "disposition": "summarize",
            "summary": "Old file",
        },
    )
    assert not retained.failed
    assert retained.durable is not None
    record_retention(history, io.BytesIO(), retained.durable)
    assert "+new" not in read(history, tools, tmp_path, "after-summary")
    items, row_ids, through = history.snapshot()
    history.rewrite([carried_row(row_ids[-1], items[-1])], through)
    assert "unchanged" in read(history, tools, tmp_path, "kept-full-read")
    _items, _ids, through = history.snapshot()
    history.rewrite([], through)
    assert "new" in read(history, tools, tmp_path, "after-compaction")
    history.close()


class ReadFilter:
    def __init__(self):
        self.sources = []

    def apply(self, output, filter_name, filter_text, cancel=None, *, cwd=None):
        self.sources.append(output.text)
        return ToolResult.from_details({
            "result_producer": "filter",
            "output": "one line",
        })


def test_filtered_read_cannot_establish_a_full_baseline(tmp_path):
    (tmp_path / "source.txt").write_text("baseline\n")
    tools = CombinedToolClient(
        client(tmp_path), result_filter=ReadFilter(), directory=tmp_path
    )
    history = ConversationHistory(HistoryStore(tmp_path / "history.jsonl"))
    read(history, tools, tmp_path, "filtered", ripgrep_filter="one")
    assert "baseline" in read(history, tools, tmp_path, "full")
    assert "unchanged" in read(history, tools, tmp_path, "repeat")
    history.close()


def test_filter_receives_full_file_even_when_history_has_baseline(tmp_path):
    (tmp_path / "source.txt").write_text("baseline\n")
    result_filter = ReadFilter()
    tools = CombinedToolClient(
        client(tmp_path), result_filter=result_filter, directory=tmp_path
    )
    history = ConversationHistory(HistoryStore(tmp_path / "history.jsonl"))
    read(history, tools, tmp_path, "initial")
    read(history, tools, tmp_path, "filtered", ripgrep_filter="baseline")
    assert "baseline" in result_filter.sources[0]
    assert "unchanged" not in result_filter.sources[0]
    history.close()


def test_rejected_read_does_not_establish_baseline(tmp_path):
    (tmp_path / "source.txt").write_text("x" * 10000)
    tools = client(tmp_path)
    history = ConversationHistory(HistoryStore(tmp_path / "history.jsonl"))
    output = read(
        history, tools, tmp_path, "rejected", expect={"expected_bytes": 0}
    )
    assert "rejected_tool_result" in output
    assert "x" * 10000 in read(history, tools, tmp_path, "accepted")
    history.close()


def test_successful_read_in_failed_batch_still_establishes_baseline(tmp_path):
    (tmp_path / "source.txt").write_text("baseline\n")
    tools = client(tmp_path)
    history = ConversationHistory(HistoryStore(tmp_path / "history.jsonl"))
    read(
        history,
        tools,
        tmp_path,
        "mixed",
        ops=[
            {"key": "inside-read", "op": "read", "path": "source.txt"},
            {"key": "inside-error", "op": "unknown"},
        ],
    )
    assert "unchanged" in read(history, tools, tmp_path, "repeat")
    history.close()
