import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from clive.constants import GOAL_FILENAME
from clive.session.goals import GoalSession


def test_goal_pause_stops_when_storage_disappears(tmp_path):
    session = tmp_path / "session"
    session.mkdir()
    goal = GoalSession(session)
    goal.command("verify")
    session.rename(tmp_path / "moved")
    with pytest.raises(FileNotFoundError):
        goal.pause()
    assert not goal.active
    assert "paused" in goal.describe()


def test_goal_corruption_isolated_until_requested(tmp_path):
    path = tmp_path / GOAL_FILENAME
    path.write_text("{")
    goal = GoalSession(tmp_path)
    assert not goal.active
    goal.pause()
    with pytest.raises(json.JSONDecodeError):
        goal.command("status")
    goal.command("clear")
    assert goal.command("new task")[1]


def test_goal_restart_pauses_and_preserves_progress(tmp_path):
    ticks = [10]
    goal = GoalSession(tmp_path, clock=lambda: ticks[0])
    assert not goal.command("")[1]
    assert not (tmp_path / GOAL_FILENAME).exists()
    assert goal.command("--budget 100 test </objective> & verify")[1]
    assert "test &lt;/objective&gt; &amp; verify" in goal.begin_turn()
    ticks[0] += 4
    goal.charge(35)
    restored = GoalSession(tmp_path, clock=lambda: ticks[0])
    assert not restored.active
    assert "paused" in restored.command("status")[0]
    ticks[0] += 80
    assert restored.command("resume")[1]
    assert "test &lt;/objective&gt; &amp; verify" in restored.begin_turn()
    ticks[0] += 5
    restored.pause()
    saved = json.loads((tmp_path / GOAL_FILENAME).read_text())
    assert saved["tokens_used"] == 35
    assert saved["token_budget"] == 100
    assert saved["elapsed_seconds"] == 9


def test_goal_budget_requires_larger_total_to_resume(tmp_path):
    goal = GoalSession(tmp_path)
    goal.command("--budget 50 verify")
    goal.begin_turn()
    goal.charge(40)
    assert goal.active
    goal.charge(12)
    goal.pause()
    assert not goal.active
    assert "budget_limited" in goal.describe()
    for args in ("resume", "resume --budget 52", "replace this"):
        with pytest.raises(ValueError):
            goal.command(args)
    assert goal.command("resume --budget 55")[1]
    goal.begin_turn()
    goal.charge(3)
    assert not goal.active


def test_goal_blocked_threshold_resets_on_resume(tmp_path):
    goal = GoalSession(tmp_path)
    for args in ("verify", "resume"):
        goal.command(args)
        for _ in range(2):
            goal.begin_turn()
            with pytest.raises(ValueError):
                goal.update("blocked")
        goal.begin_turn()
        assert "blocked" in goal.update("blocked")
        assert not goal.active


def test_goal_controls_reject_unrequested_transitions(tmp_path):
    goal = GoalSession(tmp_path)
    goal.command("verify")
    goal.begin_turn()
    for status in ("active", "budget_limited", "clear"):
        with pytest.raises(ValueError):
            goal.update(status)
    assert "paused" in goal.update("paused")
    with pytest.raises(ValueError):
        goal.update("complete")
    goal.command("resume")
    goal.begin_turn()
    assert "complete" in goal.update("complete")
    with pytest.raises(ValueError):
        goal.command("resume")
    assert goal.command("new objective")[1]
    assert not goal.command("pause")[1]
    assert not goal.command("clear")[1]
    assert not (tmp_path / GOAL_FILENAME).exists()


@pytest.mark.parametrize(
    "args",
    [
        "--budget",
        "--budget -1 task",
        "--budget 0 task",
        "--budget 1",
        "--budget foo task",
        "resume",
        "--invalid task",
    ],
)
def test_invalid_goal_command_does_not_start(tmp_path, args):
    goal = GoalSession(tmp_path)
    with pytest.raises(ValueError):
        goal.command(args)
    assert not goal.active


def test_concurrent_goal_charges_are_serialized(tmp_path):
    goal = GoalSession(tmp_path)
    goal.command("--budget 20 verify")
    goal.begin_turn()
    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(goal.charge, [1] * 20, timeout=5))
    assert "budget_limited" in goal.describe()
