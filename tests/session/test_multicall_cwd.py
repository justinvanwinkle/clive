import json

import pytest

from clive.session.multicall import expand_multicalls


def wrapper(cwd):
    return {
        "type": "function_call",
        "call_id": "batch",
        "name": "multi_tool_use_parallel",
        "arguments": json.dumps({
            "cwd": cwd,
            "tool_uses": [
                {
                    "recipient_name": "run",
                    "parameters": {"command": ["pwd"], "cwd": "/child"},
                }
            ],
        }),
    }


def test_multicall_ignores_own_cwd_and_preserves_child_override():
    records, _ = expand_multicalls(
        [wrapper("/group")],
        [{"name": "multi_tool_use_parallel"}, {"name": "run"}],
        [],
    )
    (record,) = records
    assert record.rejection is None
    assert record.item["name"] == "run"
    assert json.loads(record.replay["arguments"])["cwd"] == "/child"
    assert record.arguments["cwd"] == "/child"


@pytest.mark.parametrize("cwd", [None, "", False, 1])
def test_multicall_invalid_cwd_rejects_before_child_dispatch(cwd):
    records, _ = expand_multicalls(
        [wrapper(cwd)],
        [{"name": "multi_tool_use_parallel"}, {"name": "run"}],
        [],
    )
    (record,) = records
    assert "cwd" in record.rejection
    assert record.item["name"] == "multi_tool_use_parallel"
    assert record.item["call_id"] == "batch"
    assert json.loads(record.replay["arguments"]) == {}
    assert record.arguments["cwd"] == cwd
