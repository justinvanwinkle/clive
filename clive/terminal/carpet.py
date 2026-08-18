"""A wave packet revival drawn as one row of colored cells.

The row is the box. Column j holds position (j + 0.5)/W, and the width
fixes the rest: sampling caps the basis at W/2 modes, the packet keeps a
constant fraction of the box so it looks the same at any size, and its
momentum scales so a wider terminal shows more crossings rather than a
stretched picture.

Energies go as n squared, so every phase returns together after one
revival and the motion is exactly periodic. Time stays continuous: a row
is computed at the exact phase rather than snapped to a frame, so
lengthening the revival costs nothing and adds no stepping.

Density is carried entirely by the cell background, making a cell a
pixel rather than a glyph. Each channel rises as its own power of the
density, which is smooth everywhere rather than piecewise between stops:
blue leads, green follows, red arrives last, so a faint region is deep
blue, the middle is cyan, and only a crest reaches white. Density zero
lands on the editor background, so an empty region is invisible.
"""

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
    stopped. The packet's clock starts at the first wait and never
    resets, so whenever the strip shows it is at the phase continuous
    time has reached, not restarted per turn.
    """

    def __init__(self, config):
        self._config = config
        self._carpet = None
        self._armed = False
        self._last_activity = None
        self._started = None

    @property
    def is_armed(self):
        return self._armed

    def begin(self, moment):
        self._armed = True
        self._last_activity = None
        if self._started is None:
            self._started = moment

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

    def row(self, moment, width):
        if self._carpet is None or self._carpet.width != width:
            self._carpet = Carpet(width, self._config)
        return self._carpet.row(moment - self._started)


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
        return self._render((moment / self._config.revival_seconds) % 1.0)

    def _expand(self):
        """Project the packet onto the modes the width can carry."""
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

    def _basis_table(self):
        return [
            [
                math.sqrt(2) * math.sin(mode * math.pi * position)
                for position in self._positions
            ]
            for mode in self._modes
        ]

    def _density(self, phase):
        turned = [
            coefficient * cmath.exp(-2j * math.pi * mode * mode * phase)
            for mode, coefficient in zip(
                self._modes, self._coefficients, strict=True
            )
        ]
        density = []
        for column in range(self._width):
            amplitude = 0j
            for index, value in enumerate(turned):
                amplitude += value * self._basis[index][column]
            density.append(abs(amplitude) ** 2)
        return density

    def _render(self, phase):
        parts = []
        previous = None
        for value in self._density(phase):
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
