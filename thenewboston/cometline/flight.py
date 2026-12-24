"""Replays a Cometline flight from its sky and the ticks between its taps, and works out what it scored.

The browser plays the same rules one tick at a time (`src/pages/Cometline/engine/flight.ts` in the frontend), so any
change here must be made there too. `tests/flights.json` holds flights the browser's engine flew: both sides must
agree on every one of them. The time a comet spends circling a star is skipped over instead of stepped through, which
keeps a replay to a few milliseconds.
"""

from math import inf, sqrt

from .sky import PI, WIDTH, Sky

SPEED = 6.5
COINS_PER_SPARK = 10
MAX_SPARKS = 3
TICKS_PER_SECOND = 60
MAX_TICKS = 108000
MAX_TAPS = 4000
# How near the edge of a ring a comet has to come in for it to count as a graze
GRAZE = 0.75
CHAIN_STEP = 4
MAX_MULTIPLIER = 5
COIN_REACH = 17
FLIGHT_LIMIT = 62
SPARK_DELAY = 6
POINTS = 10
COIN_POINTS = 5


class InvalidFlight(Exception):
    """The taps do not describe a flight anyone could have flown."""


def turn(x, y, direction, lap, ticks):
    """The direction from a star's center after circling it for a number of ticks."""
    half = PI / lap
    cosine = (1 - half * half) / (1 + half * half)
    sine = (2 * half) / (1 + half * half)
    turn_x, turn_y = 1, 0
    while ticks > 0:
        if ticks & 1:
            turn_x, turn_y = turn_x * cosine - turn_y * sine, turn_x * sine + turn_y * cosine
        cosine, sine = cosine * cosine - sine * sine, 2 * cosine * sine
        ticks >>= 1
    turn_y *= direction
    return x * turn_x - y * turn_y, x * turn_y + y * turn_x


class Flight:
    def __init__(self, seed):
        self.sky = Sky(seed)
        self.sky.grow_to(6)
        self.best_chain = self.chain = self.coins = self.score = self.stars = 0
        # The star the comet circles, or the one it just left
        self.star = 0
        self.sparks = 1
        self.next_spark = COINS_PER_SPARK
        self.taken = set()
        self.flying = self.over = False
        self.orbited = self.flown = 0
        # The clock starts when the comet leaves the first star, so everyone's drifting stars line up
        self.tick = 0
        self.direction = 1
        self.heading = (0, -1)
        self.vx = self.vy = 0
        self._place()

    def tap(self):
        if not self.flying:
            self._launch()
            return
        if self.sparks <= 0 or self.flown < SPARK_DELAY:
            raise InvalidFlight('A tap in open sky needs a spark.')
        nearest, nearest_square = None, inf
        for star in self.sky.stars[self.star + 1 : self.star + 6]:
            dx = star.x_at(self.tick) - self.x
            dy = star.y - self.y
            square = dx * dx + dy * dy
            if square < nearest_square:
                nearest, nearest_square = star, square
        distance = sqrt(nearest_square)
        self.vx = (SPEED * (nearest.x_at(self.tick) - self.x)) / distance
        self.vy = (SPEED * (nearest.y - self.y)) / distance
        self.flown = 0
        self.sparks -= 1

    def advance(self, ticks):
        """Move this many ticks, or until the flight is over."""
        while ticks > 0 and not self.over:
            if self.flying:
                self.tick += 1
                ticks -= 1
                self._fly()
            elif self.star == 0:
                # The first star never burns out, and the clock waits for the first tap
                self.orbited += ticks
                self._place()
                return
            else:
                fuse = self.sky.stars[self.star].fuse
                # The browser stops a flight at the time limit, so circling cannot skip past it either
                wait = min(ticks, fuse - self.orbited, MAX_TICKS - self.tick)
                self.orbited += wait
                self.tick += wait
                ticks -= wait
                self._place()
                if self.orbited >= fuse:
                    self._launch()
                    # Burning out ends the browser's tick before it looks at the clock
                    continue
            if self.tick >= MAX_TICKS:
                self.over = True

    def _catch(self, index):
        star = self.sky.stars[index]
        dx = self.x - star.x_at(self.tick)
        dy = self.y - star.y
        distance = sqrt(dx * dx + dy * dy)
        cross = dx * self.vy - dy * self.vx
        stars = max(0, index - self.stars)
        self.chain = self.chain + 1 if stars > 0 else 0
        self.best_chain = max(self.best_chain, self.chain)
        if stars > 0:
            multiplier = min(MAX_MULTIPLIER, 1 + self.chain // CHAIN_STEP)
            graze = abs(cross) / SPEED >= GRAZE * star.radius
            # Every star flown past counts twice, and a graze is worth one more star
            self.score += POINTS * multiplier * (2 * stars - 1 + (1 if graze else 0))
            self.stars = index
        self.direction = 1 if cross >= 0 else -1
        self.heading = (dx / distance, dy / distance)
        self.orbited = 0
        self.flying = False
        self.star = index
        self.sky.grow_to(index + 6)
        self._place()

    def _fly(self):
        self.x += self.vx
        self.y += self.vy
        self.flown += 1
        x, y = self.x, self.y
        first = max(0, self.star - 1)
        gaps = self.sky.gaps[first : self.star + 6]
        for gap, between in enumerate(gaps, first):
            for index, (coin_x, coin_y, value) in enumerate(between.coins):
                dx = x - coin_x
                dy = y - coin_y
                if dx * dx + dy * dy < COIN_REACH * COIN_REACH and (gap, index) not in self.taken:
                    self.taken.add((gap, index))
                    self.coins += value
                    self.score += COIN_POINTS * value
                    while self.coins >= self.next_spark:
                        self.next_spark += COINS_PER_SPARK
                        self.sparks = min(MAX_SPARKS, self.sparks + 1)
        for between in gaps:
            for hole_x, hole_y, radius in between.holes:
                dx = x - hole_x
                dy = y - hole_y
                reach = radius + 5
                if dx * dx + dy * dy < reach * reach:
                    self.over = True
                    return
        for index, star in enumerate(self.sky.stars[first : self.star + 6], first):
            if index != self.star:
                dx = x - star.x_at(self.tick)
                dy = y - star.y
                if dx * dx + dy * dy < star.radius * star.radius:
                    self._catch(index)
                    return
        if self.flown >= FLIGHT_LIMIT or x < -40 or x > WIDTH + 40:
            self.over = True

    def _launch(self):
        star = self.sky.stars[self.star]
        x, y = turn(*self.heading, self.direction, star.lap, self.orbited)
        self.vx = -(SPEED * self.direction * y)
        self.vy = SPEED * self.direction * x
        if self.star > 0 and self.orbited > star.lap:
            # Staying longer than one lap costs the comet its chain
            self.chain = 0
        self.flown = 0
        self.flying = True

    def _place(self):
        star = self.sky.stars[self.star]
        x, y = turn(*self.heading, self.direction, star.lap, self.orbited)
        self.x = star.x_at(self.tick) + star.radius * x
        self.y = star.y + star.radius * y


def replay(seed, taps):
    """Fly a recorded flight to its end. Raises InvalidFlight if a tap could not have happened."""
    if not taps or len(taps) > MAX_TAPS:
        raise InvalidFlight('A flight needs at least one tap.')
    flight = Flight(seed)
    # The tick a tap falls on also moves the comet, so it counts toward the next wait
    waited = 0
    for wait in taps:
        if wait < waited:
            raise InvalidFlight('Two taps cannot share a tick.')
        flight.advance(wait - waited)
        if flight.over:
            raise InvalidFlight('A tap came after the flight was over.')
        flight.tap()
        flight.advance(1)
        waited = 1
    flight.advance(MAX_TICKS)
    return flight
