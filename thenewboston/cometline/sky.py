"""The sky of a Cometline flight, grown one star at a time from its seed.

The browser grows the same sky to draw it (`src/pages/Cometline/engine/sky.ts` in the frontend). Both sides must draw
the same random numbers in the same order and use only + - * / and square roots, which every machine rounds alike.
Sines, cosines and powers are not, so they never appear here.
"""

from dataclasses import dataclass, field
from math import floor, sqrt

PI = 3.141592653589793
WIDTH = 360
# The nearest a star's center comes to either edge of the sky
MARGIN = 72
MASK = 0xFFFFFFFF


@dataclass(slots=True)
class Star:
    x: float
    y: float
    radius: float
    # The ticks one trip around the star takes
    lap: int = 150
    # The ticks before the star burns out and lets go. The first star never does.
    fuse: int = 0
    # How far the star drifts to either side of its place, and in how many ticks it comes back
    amplitude: float = 0
    period: int = 1
    phase: int = 0

    def x_at(self, tick):
        """Where a drifting star's center is: a swing that slows down before it turns around."""
        if self.amplitude == 0:
            return self.x
        place = ((tick + self.phase) % self.period) / self.period
        swing = 4 * place - 1 if place < 0.5 else 3 - 4 * place
        return self.x + self.amplitude * swing * (1.5 - 0.5 * swing * swing)


@dataclass(slots=True)
class Gap:
    """Whatever lies between a star and the one before it."""

    # (x, y, value)
    coins: list = field(default_factory=list)
    # (x, y, radius)
    holes: list = field(default_factory=list)


class Sky:
    def __init__(self, seed):
        self.state = (seed & MASK) or 1
        # Small seeds start with small numbers: let them mix first
        for _ in range(12):
            self.random()
        self.stars = [Star(x=WIDTH / 2, y=0, radius=56)]
        self.gaps = [Gap()]

    def random(self):
        state = self.state
        state ^= (state << 13) & MASK
        state ^= state >> 17
        state ^= (state << 5) & MASK
        self.state = state
        return state / 4294967296

    def grow_to(self, index):
        """Make sure the sky reaches at least this star."""
        while len(self.stars) <= index:
            self._grow()

    def _grow(self):
        index = len(self.stars)
        previous = self.stars[index - 1]
        # How deep into the sky this star is: 0 at the start, halfway at 40 stars, never quite 1
        depth = index / (index + 40)
        radius = 56 - 32 * depth + (self.random() - 0.5) * 8
        distance = max(128 + 80 * depth + (self.random() - 0.5) * 28, previous.radius + radius + 22)
        reach = distance * 0.8
        low = max(MARGIN, previous.x - reach)
        high = min(WIDTH - MARGIN, previous.x + reach)
        x = low + self.random() * (high - low)
        y = previous.y + sqrt(distance * distance - (x - previous.x) * (x - previous.x))

        amplitude, period, phase = 0, 1, 0
        if index >= 8 and self.random() < 0.2 + 0.25 * depth:
            amplitude = min(18 + self.random() * 30, x - 46, WIDTH - 46 - x)
            period = 230 + floor(self.random() * 110)
            phase = floor(self.random() * period)

        # The last star turns at the speed that leaves this many ticks to let go and still reach this one
        ticks_to_let_go = 4 + 17 / (1 + index / 20)
        previous.lap = min(210, max(76, floor((ticks_to_let_go * PI * distance) / radius)))
        if index > 1:
            previous.fuse = floor(previous.lap * (4 - 2.4 * depth))

        star = Star(x=x, y=y, radius=radius, amplitude=amplitude, period=period, phase=phase)
        gap = Gap()
        self.stars.append(star)
        self.gaps.append(gap)
        if index >= 2:
            self._add_coins(gap, previous, star, index)
        if index >= 16:
            self._add_hole(gap, previous, star, depth)

    def _add_coins(self, gap, previous, star, index):
        kind = self.random()
        if kind < 0.5:
            # A trail of coins along a line the comet can really fly: off one side of the last star, toward the next.
            # Half of them end at the very edge of the next star, so taking them all means grazing it.
            side = -1 if self.random() < 0.5 else 1
            bend = 0 if self.random() < 0.5 else 0.86
            wanted = 3 + floor(self.random() * 3)
            dx = star.x - previous.x
            dy = star.y - previous.y
            distance = sqrt(dx * dx + dy * dy)
            start_x = previous.x + (side * previous.radius * dy) / distance
            start_y = previous.y - (side * previous.radius * dx) / distance
            end_x = star.x + (side * bend * star.radius * dy) / distance
            end_y = star.y - (side * bend * star.radius * dx) / distance
            line_x = end_x - start_x
            line_y = end_y - start_y
            length = sqrt(line_x * line_x + line_y * line_y)
            room = length - 24 - star.radius * sqrt(1 - bend * bend) - 10
            if room > 0:
                for coin in range(min(wanted, floor(room / 21) + 1)):
                    along = (24 + coin * 21) / length
                    gap.coins.append((start_x + line_x * along, start_y + line_y * along, 1))
        elif kind < 0.72 and index >= 5:
            # A big coin halfway along the shortcut that skips the last star, where that star leaves the way open
            origin = self.stars[index - 2]
            dx = star.x - origin.x
            dy = star.y - origin.y
            distance = sqrt(dx * dx + dy * dy)
            offset = abs((previous.x - origin.x) * dy - (previous.y - origin.y) * dx) / distance
            if offset > previous.radius + previous.amplitude + 6 and distance < 370:
                gap.coins.append((origin.x + dx / 2, origin.y + dy / 2, 5))

    def _add_hole(self, gap, previous, star, depth):
        if self.random() >= 0.24 + 0.26 * depth:
            return
        along = 0.36 + self.random() * 0.28
        side = -1 if self.random() < 0.5 else 1
        radius = 10 + self.random() * 4
        dx = star.x - previous.x
        dy = star.y - previous.y
        distance = sqrt(dx * dx + dy * dy)
        aside = side * (star.radius * 0.6 + 22 + self.random() * 24)
        x = previous.x + dx * along + (aside * dy) / distance
        y = previous.y + dy * along - (aside * dx) / distance
        if x < 14 or x > WIDTH - 14:
            return
        for near in (previous, star):
            # A hole never touches a ring, so circling a star is always safe
            near_x = x - near.x
            near_y = y - near.y
            reach = near.radius + near.amplitude + radius + 8
            if near_x * near_x + near_y * near_y <= reach * reach:
                return
        gap.holes.append((x, y, radius))
