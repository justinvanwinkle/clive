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
import time

from clive.constants import BRIGHTEST_CHANNEL
from clive.constants import CARPET_SYNC_SECONDS
from clive.constants import DEFAULT_BACKGROUND
from clive.terminal.carpet_link import CarpetLink


class _SharedCarpetUnavailable(Exception):
    pass


class WaitIndicator:
    """Decides when the strip shows and supplies the row to draw.

    The strip appears the moment a request is sent, so a wait is never
    silent, and disappears as soon as anything is displayed. It returns
    whenever the display stays quiet for longer than the quiet period,
    which is what distinguishes a model still thinking from one that has
    stopped. The packet's phase is anchored to wall-clock time, so it
    survives process and session restarts without state to restore.
    """

    def __init__(self, config, member_id=None, initial_width=None):
        self._config = config
        self._carpet = None
        self._link = CarpetLink(member_id) if member_id is not None else None
        self._linked_carpet = None
        self._events = None
        self._next_sync = 0.0
        self._armed = False
        self._last_activity = None
        if self._link is not None and initial_width is not None:
            try:
                self._link.start(initial_width, time.time())
            except Exception:
                self._link.close()
                self._link = None

    @property
    def is_armed(self):
        return self._armed

    def begin(self):
        self._armed = True
        self._last_activity = None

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
        if self._link is not None:
            try:
                if self._events is None or wall_time >= self._next_sync:
                    self._events = self._link.snapshot(width, wall_time)
                    self._next_sync = wall_time + CARPET_SYNC_SECONDS
                if self._linked_carpet is None:
                    self._linked_carpet = LinkedCarpet(
                        self._link.member_id, self._config
                    )
                return self._linked_carpet.row(self._events, wall_time)
            except Exception:
                self._link.close()
                self._link = None
                self._linked_carpet = None
        if self._carpet is None or self._carpet.width != width:
            self._carpet = Carpet(width, self._config)
        return self._carpet.row(wall_time)

    def close(self):
        if self._link is not None:
            self._link.close()


class Carpet:
    """One revival of a packet in a box, rendered a row at a time."""

    def __init__(
        self,
        width,
        config,
        amplitudes=None,
        reference_width=None,
    ):
        self._width = width
        self._config = config
        if reference_width is None:
            reference_width = width
        self._phase_scale = (reference_width / width) ** 2
        self._background = tuple(config.baseline_rgb)
        self._positions = [(index + 0.5) / width for index in range(width)]
        if amplitudes is None:
            self._modes, self._coefficients = self._expand()
        else:
            self._modes, self._coefficients = self._project(amplitudes)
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

    def _project(self, amplitudes):
        modes = list(range(1, self._width // 2 + 1))
        coefficients = []
        for mode in modes:
            total = sum(
                amplitude
                * math.sqrt(2)
                * math.sin(mode * math.pi * position)
                for amplitude, position in zip(
                    amplitudes, self._positions, strict=True
                )
            )
            coefficients.append(total / self._width)
        norm = math.sqrt(sum(abs(value) ** 2 for value in coefficients))
        if not norm:
            return self._expand()
        return modes, [value / norm for value in coefficients]

    def _amplitudes(self, phase):
        turned = [
            coefficient
            * cmath.exp(
                -2j
                * math.pi
                * mode
                * mode
                * phase
                * self._phase_scale
            )
            for mode, coefficient in zip(
                self._modes, self._coefficients, strict=True
            )
        ]
        return [
            sum(
                value * self._basis[index][column]
                for index, value in enumerate(turned)
            )
            for column in range(self._width)
        ]

    def _density(self, phase):
        return [abs(value) ** 2 for value in self._amplitudes(phase)]

    def _render(self, phase):
        return self._render_density(self._density(phase))

    def render_segment(self, phase, start, width):
        density = self._density(phase)[start : start + width]
        return self._render_density(density)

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


class LinkedCarpet:
    """Replays geometry quenches and renders one member's spatial slice."""

    def __init__(self, member_id, config):
        self._member_id = member_id
        self._config = config
        self._signature = None
        self._carpet = None
        self._epoch = None
        self._reference_width = None
        self._members = {}

    def row(self, rows, wall_time):
        signature = rows[-1][0] if rows else None
        if signature != self._signature:
            self._rebuild(rows)
            self._signature = signature
        carpet = self._carpet
        epoch = self._epoch
        if carpet is None or epoch is None:
            raise _SharedCarpetUnavailable
        start = 0
        width = None
        for member_id, member_width in self._members.items():
            if member_id == self._member_id:
                width = member_width
                break
            start += member_width
        if width is None:
            raise _SharedCarpetUnavailable
        phase = ((wall_time - epoch) / self._config.revival_seconds) % 1.0
        return carpet.render_segment(phase, start, width)

    def _rebuild(self, rows):
        self._carpet = None
        self._epoch = None
        self._reference_width = None
        self._members = {}
        for _, wall_time, member_id, kind, width in rows:
            if kind == "join":
                self._change(wall_time, member_id, width, "join")
            elif kind == "resize":
                self._change(wall_time, member_id, width, "resize")
            elif kind == "leave":
                self._change(wall_time, member_id, None, "leave")

    def _change(self, wall_time, member_id, width, kind):
        if self._carpet is None:
            if kind != "join" or width is None:
                return
            self._members[member_id] = width
            self._carpet = Carpet(width, self._config)
            self._epoch = wall_time
            self._reference_width = width
            return
        amplitudes = self._state_at(wall_time)
        offset = 0
        for current_id, current_width in self._members.items():
            if current_id == member_id:
                break
            offset += current_width
        if kind == "join" and width is not None:
            amplitudes.extend([0j] * width)
            self._members[member_id] = width
        elif kind == "resize" and width is not None:
            old_width = self._members.get(member_id)
            if old_width is None:
                return
            if width > old_width:
                amplitudes[offset + old_width : offset + old_width] = [
                    0j
                ] * (width - old_width)
            else:
                del amplitudes[offset + width : offset + old_width]
            self._members[member_id] = width
        elif kind == "leave":
            old_width = self._members.pop(member_id, None)
            if old_width is None:
                return
            del amplitudes[offset : offset + old_width]
        if not amplitudes:
            self._carpet = None
            self._epoch = None
            self._reference_width = None
            return
        self._carpet = Carpet(
            len(amplitudes),
            self._config,
            amplitudes,
            reference_width=self._reference_width,
        )
        self._epoch = wall_time

    def _state_at(self, wall_time):
        assert self._carpet is not None
        assert self._epoch is not None
        phase = (
            (wall_time - self._epoch) / self._config.revival_seconds
        ) % 1.0
        return self._carpet._amplitudes(phase)
