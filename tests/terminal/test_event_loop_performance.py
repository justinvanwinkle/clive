import logging
import queue
import time

import pytest

from clive.constants import EVENT_LOOP_CPU_STALL_SECONDS
from clive.constants import EVENT_LOOP_WALL_STALL_SECONDS
from clive.terminal.input import TerminalRenderer

DISPATCH_SAMPLES = 100
COALESCED_WRITE_CHARACTERS = 4096


class PerformanceRenderer(TerminalRenderer):
    def __init__(self):
        self._commands = queue.Queue()

    def _execute(self, command):
        del command
        return False


def _dispatch_durations(renderer, command, samples):
    durations = []
    for _ in range(samples):
        wall_started = time.perf_counter()
        cpu_started = time.thread_time()
        renderer._dispatch(command)
        durations.append((
            time.thread_time() - cpu_started,
            time.perf_counter() - wall_started,
        ))
    return durations


def _assert_within_dispatch_budgets(durations):
    assert max(cpu for cpu, _ in durations) <= EVENT_LOOP_CPU_STALL_SECONDS
    assert max(wall for _, wall in durations) <= EVENT_LOOP_WALL_STALL_SECONDS


def test_noop_event_dispatch_stays_within_latency_budgets():
    renderer = PerformanceRenderer()

    command = (renderer._flush, (), None)
    durations = _dispatch_durations(renderer, command, DISPATCH_SAMPLES)

    _assert_within_dispatch_budgets(durations)


def test_maximum_write_batch_dispatch_stays_within_latency_budgets():
    renderer = PerformanceRenderer()
    for _ in range(COALESCED_WRITE_CHARACTERS):
        renderer._commands.put((renderer._write_output, ("x",), None))

    durations = _dispatch_durations(
        renderer, (renderer._write_output, ("x",), None), 1
    )

    _assert_within_dispatch_budgets(durations)


@pytest.mark.parametrize(
    ("cpu_seconds", "wall_seconds"),
    [
        (EVENT_LOOP_CPU_STALL_SECONDS + 0.001, 0),
        (0, EVENT_LOOP_WALL_STALL_SECONDS + 0.001),
    ],
)
def test_dispatch_budget_violation_logs_critical(
    monkeypatch, caplog, cpu_seconds, wall_seconds
):
    renderer = PerformanceRenderer()
    wall_values = iter((10.0, 10.0 + wall_seconds))
    cpu_values = iter((20.0, 20.0 + cpu_seconds))
    monkeypatch.setattr(time, "perf_counter", lambda: next(wall_values))
    monkeypatch.setattr(time, "thread_time", lambda: next(cpu_values))

    with caplog.at_level(logging.CRITICAL):
        renderer._dispatch((renderer._flush, (), None))

    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.CRITICAL
    assert "terminal event loop stalled event=flush" in record.message
