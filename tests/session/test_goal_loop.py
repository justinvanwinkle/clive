import json

import pytest

from clive.providers.http import RequestCancelled
from tests.session import test_loop

session_runner = test_loop.session_runner


class GoalModel(test_loop.ToolModel):
    def __init__(self, *steps):
        super().__init__()
        self.steps = iter(steps)
        self.catalogs = []

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        self._record_input(input_items, instructions)
        self.catalogs.append({tool["name"] for tool in tools or ()})
        step = next(self.steps, None)
        if step is None:
            pytest.fail("Unexpected provider request after goal stopped")
        if isinstance(step, Exception):
            raise step
        if step == "final":
            return self._final()
        return self._update_goal(step)

    def _update_goal(self, status):
        yield from ()
        return {
            "output": [
                {
                    "type": "function_call",
                    "call_id": "complete_goal",
                    "name": "update_goal",
                    "arguments": json.dumps({
                        "status": status,
                        "key": "finish",
                        "expect": {"expected_bytes": 1000},
                    }),
                }
            ],
            "usage": test_loop.TEST_USAGE,
        }


def test_queued_pause_preempts_continuation(session_runner, tmp_path):
    model = GoalModel("final", "final")
    session_runner(
        "/goal Verify migration\n/goal pause\nNew question\n/exit\n",
        model,
        input_waiting=lambda: True,
    )
    goal = json.loads((tmp_path / "goal.json").read_text())
    assert goal["status"] == "paused"
    assert goal["turns"] == 1
    assert "update_goal" in model.catalogs[0]
    assert "update_goal" not in model.catalogs[1]
    assert "New question" in str(model.inputs[1][-1])


def test_goal_continues_until_update_goal_completes(session_runner, tmp_path):
    model = GoalModel("final", "complete", "final")
    output, _, _ = session_runner(
        "/goal Verify migration\n/exit\n",
        model,
        tool_client=test_loop.EmptyToolClient(),
    )

    assert len(model.inputs) == 3, output
    for request in model.inputs[:2]:
        assert any(
            item.get("role") == "developer" and "Verify migration" in str(item)
            for item in request
        )
    assert "update_goal" in model.catalogs[1]
    assert not model.catalogs[2]
    assert any(
        item.get("call_id") == "complete_goal"
        and item["type"] == "function_call_output"
        for item in model.inputs[2]
    )
    goal = json.loads((tmp_path / "goal.json").read_text())
    assert goal["status"] == "complete"
    assert goal["turns"] == 2
    assert goal["objective"] == "Verify migration"


@pytest.mark.parametrize("last_step", ["final", "complete"])
def test_goal_budget_stops_before_more_work(
    session_runner, tmp_path, last_step
):
    model = GoalModel("final", last_step)
    _, conversation, _ = session_runner(
        "/goal --budget 4 Verify migration\n/exit\n",
        model,
        tool_client=test_loop.EmptyToolClient(),
    )

    assert len(model.inputs) == 2
    if last_step == "complete":
        assert any(
            item.get("call_id") == "complete_goal"
            and item["type"] == "function_call_output"
            for item in json.loads(conversation)
        )
    goal = json.loads((tmp_path / "goal.json").read_text())
    assert goal["status"] == "budget_limited"
    assert goal["tokens_used"] == goal["token_budget"] == 4


@pytest.mark.parametrize("error", [RequestCancelled, OSError])
def test_goal_failure_pauses_without_retry(session_runner, tmp_path, error):
    model = GoalModel("final", error())
    session_runner(
        "/goal Verify migration\n/exit\n",
        model,
        tool_client=test_loop.EmptyToolClient(),
    )

    assert len(model.inputs) == 2
    goal = json.loads((tmp_path / "goal.json").read_text())
    assert goal["status"] == "paused"
