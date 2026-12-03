import cmath
import math

from clive.constants import BRIGHTEST_CHANNEL
from clive.constants import DEFAULT_BACKGROUND


class WaitIndicator:
    """Decides when the strip shows and supplies the row to draw.

    The strip appears the moment a request is sent, so a wait is never
    silent, and disappears as soon as anything is displayed. It returns
    whenever the display stays quiet for longer than the quiet period,
    which is what distinguishes a model still thinking from one that has
    stopped. The packet's phase is anchored to wall-clock time, so it
    survives process and session restarts without state to restore.
    """

    def __init__(self, config):
        self._config = config
        self._carpet = None
        self._armed = False
        self._last_activity = None

    @property
    def is_armed(self):
        return self._armed

    def begin(self, speed):
        self._armed = True
        self._last_activity = None
        self._speed = speed

    def note_activity(self, moment):
        self._last_activity = moment

    def end(self):
        self._armed = False
        self._last_activity = None

    def is_visible(self, moment):
        if not self._armed:
            return False
        if self._last_activity is None:
            return True
        return moment - self._last_activity >= self._config.quiet_seconds

    @property
    def frame_seconds(self):
        return self._config.frame_seconds

    def row(self, wall_time, width):
        if self._carpet is None or self._carpet.width != width:
            self._carpet = Carpet(width, self._config)
        return self._carpet.row(wall_time * self._speed)


class Carpet:
    """One revival of a packet in a box, rendered a row at a time."""

    def __init__(self, width, config):
        self._width = width
        self._config = config
        self._background = tuple(config.baseline_rgb)
        self._positions = [(index + 0.5) / width for index in range(width)]
        self._modes, self._coefficients = self._expand()
        self._basis = self._basis_table()
        self._peak = max(self._density(0.0)) or 1.0

    @property
    def width(self):
        return self._width

    def row(self, moment):
        """The row for a moment in seconds, at its exact phase."""
        phase = (moment / self._config.revival_seconds) % 1.0
        return self._render_density(self._density(phase))

    def _expand(self):
        """Project the packet onto the modes the width can carry."""
        center = 0.25
        momentum = math.pi * max(
            4, round(self._width * self._config.crossings_per_column)
        )
        samples = max(400, self._width * 8)
        # The packet is independent of the mode being projected onto it.
        # Reuse samples without changing quadrature or summation order.
        packet_samples = []
        for index in range(samples + 1):
            position = index / samples
            weight = 0.5 if index in (0, samples) else 1.0
            offset = position - center
            packet = cmath.exp(
                -offset * offset / (2 * self._config.packet_width**2)
            ) * cmath.exp(1j * momentum * position)
            packet_samples.append((position, weight, packet))
        modes = []
        coefficients = []
        for mode in range(1, self._width // 2 + 1):
            total = 0j
            for position, weight, packet in packet_samples:
                basis = math.sqrt(2) * math.sin(mode * math.pi * position)
                total += weight * basis * packet
            coefficient = total / samples
            if abs(coefficient) > self._config.negligible_mode:
                modes.append(mode)
                coefficients.append(coefficient)
        norm = math.sqrt(sum(abs(value) ** 2 for value in coefficients))
        return modes, [value / norm for value in coefficients]

    def _basis_table(self):
        rows = []
        for mode in self._modes:
            scale = mode * math.pi
            row = [
                math.sqrt(2) * math.sin(scale * position)
                for position in self._positions
            ]
            rows.append(row)
        return rows

    def _amplitudes(self, phase):
        turned = [
            coefficient * cmath.exp(-2j * math.pi * mode * mode * phase)
            for mode, coefficient in zip(
                self._modes, self._coefficients, strict=True
            )
        ]
        amplitudes = []
        for column in range(self._width):
            total = 0j
            for index, value in enumerate(turned):
                total += value * self._basis[index][column]
            amplitudes.append(total)
        return amplitudes

    def _density(self, phase):
        return [abs(value) ** 2 for value in self._amplitudes(phase)]

    def _render_density(self, density):
        parts = []
        previous = None
        for value in density:
            level = min(value / self._peak, 1.0) ** self._config.contrast
            color = self._color(level)
            if color != previous:
                parts.append(_escape(color, self._config.visible_channel))
                previous = color
            parts.append(" ")
        parts.append(DEFAULT_BACKGROUND)
        return "".join(parts)

    def _color(self, level):
        return tuple(
            round(base + (BRIGHTEST_CHANNEL - base) * level**exponent)
            for base, exponent in zip(
                self._background, self._config.channel_exponents, strict=True
            )
        )


def _escape(color, visible_channel):
    """The background escape for a cell, clearing where it is empty.

    A cell with no packet in it takes the terminal's own background
    rather than a color of its own, so the strip clears the row it
    occupies instead of tinting the whole width.
    """
    if max(color) < visible_channel:
        return DEFAULT_BACKGROUND
    red, green, blue = color
    return f"\x1b[48;2;{red};{green};{blue}m"
