import pytest

from clive.tools.goal import UpdateGoalTool


class ActiveGoal:
    def __init__(self):
        self.status = "active"

    def update(self, status):
        if self.status != "active":
            message = "No active goal"
            raise ValueError(message)
        self.status = status
        return f"Goal {status}"


@pytest.mark.parametrize("status", ["complete", "blocked", "paused"])
def test_update_goal_only_changes_state_on_execution(status):
    goal = ActiveGoal()
    tool = UpdateGoalTool(goal)
    operation = tool.from_dict({"status": status}, None)
    assert goal.status == "active"
    result = operation.execute(None)
    assert not result.failed
    assert result.text == f"Goal {status}"
    assert goal.status == status
    rejected = operation.execute(None)
    assert rejected.failed
    assert tool.present({}, rejected).kind == "error"


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"status": "active"},
        {"status": "budget_limited"},
        {"status": ["complete"]},
        {"status": "complete", "objective": "less work"},
        {"status": "paused", "token_budget": 999},
    ],
)
def test_update_goal_rejects_invalid_arguments(fields):
    goal = ActiveGoal()
    with pytest.raises(ValueError, match="status"):
        UpdateGoalTool(goal).from_dict(fields, None)
    assert goal.status == "active"
