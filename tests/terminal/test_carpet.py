import cmath
import math

import pytest

from clive.configuration import load_config
from clive.terminal.carpet import Carpet
from clive.terminal.carpet import WaitIndicator


@pytest.mark.parametrize("width", [1, 2, 39, 100, 200])
def test_carpet_matches_reference_expansion(tmp_path, width):
    with load_config(None, workspace=tmp_path) as config:
        waiting = config.display.waiting
    actual = Carpet(width, waiting)
    reference = ReferenceCarpet(width, waiting)

    assert actual._modes == reference._modes
    assert actual._coefficients == reference._coefficients
    for moment in (0, 123.25, 900, 1800, 1_800_000_123.25):
        assert actual.row(moment) == reference.row(moment)


def test_wait_indicator_quiet_period_and_lifecycle(tmp_path):
    with load_config(None, workspace=tmp_path) as config:
        waiting = config.display.waiting
    indicator = WaitIndicator(waiting)

    assert not indicator.is_visible(10)
    indicator.begin(1)
    assert indicator.is_visible(10)
    indicator.note_activity(10)
    boundary = 10 + waiting.quiet_seconds
    assert not indicator.is_visible(math.nextafter(boundary, -math.inf))
    assert indicator.is_visible(boundary)
    indicator.note_activity(boundary)
    assert not indicator.is_visible(boundary)
    indicator.end()
    assert not indicator.is_visible(boundary + waiting.quiet_seconds)
    indicator.begin(1)
    assert indicator.is_visible(boundary)


class ReferenceCarpet(Carpet):
    # Keep the original quadrature as an independent optimization oracle.
    def _expand(self):
        center = 0.25
        momentum = math.pi * max(
            4, round(self._width * self._config.crossings_per_column)
        )
        samples = max(400, self._width * 8)
        modes = []
        coefficients = []
        for mode in range(1, self._width // 2 + 1):
            total = 0j
            for index in range(samples + 1):
                position = index / samples
                weight = 0.5 if index in (0, samples) else 1.0
                offset = position - center
                packet = cmath.exp(
                    -offset * offset / (2 * self._config.packet_width**2)
                ) * cmath.exp(1j * momentum * position)
                basis = math.sqrt(2) * math.sin(mode * math.pi * position)
                total += weight * basis * packet
            coefficient = total / samples
            if abs(coefficient) > self._config.negligible_mode:
                modes.append(mode)
                coefficients.append(coefficient)
        norm = math.sqrt(sum(abs(value) ** 2 for value in coefficients))
        return modes, [value / norm for value in coefficients]


def test_wait_indicator_phase_survives_recreation(tmp_path):
    config_owner = load_config(None, workspace=tmp_path)
    with config_owner as config:
        waiting_config = config.display.waiting

    before_restart = WaitIndicator(waiting_config)
    after_restart = WaitIndicator(waiting_config)
    before_restart.begin(1)
    after_restart.begin(1)

    wall_time = 1_800_000_123.25
    assert before_restart.row(wall_time, 40) == after_restart.row(wall_time, 40)


def test_wait_indicator_scales_phase_by_modified_file_count(tmp_path):
    config_owner = load_config(None, workspace=tmp_path)
    with config_owner as config:
        waiting_config = config.display.waiting
    indicator = WaitIndicator(waiting_config)
    speed = math.log(2) + 1
    indicator.begin(speed)
    wall_time = 1_800_000_123.25

    assert indicator.row(wall_time, 40) == Carpet(40, waiting_config).row(
        wall_time * speed
    )
