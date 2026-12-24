"""The server's copy of the rules must agree with the browser's on every flight, down to the last digit."""

import json
from pathlib import Path

import pytest

from thenewboston.cometline.flight import MAX_TICKS, InvalidFlight, replay
from thenewboston.cometline.sky import WIDTH, Sky

FLIGHTS = json.loads((Path(__file__).parent / 'flights.json').read_text())


@pytest.mark.parametrize('flown', FLIGHTS, ids=lambda flown: str(flown['seed']))
def test_a_replay_matches_the_flight_the_browser_flew(flown):
    flight = replay(flown['seed'], flown['taps'])
    assert {
        'best_chain': flight.best_chain,
        'coins': flight.coins,
        'score': flight.score,
        'stars': flight.stars,
        'ticks': flight.tick,
        'x': flight.x,
        'y': flight.y,
    } == {name: value for name, value in flown.items() if name not in ('seed', 'taps')}


def test_a_sky_keeps_every_star_in_reach_and_every_ring_clear_of_holes():
    for seed in range(1, 40):
        sky = Sky(seed)
        sky.grow_to(120)
        for index, star in enumerate(sky.stars[1:], 1):
            previous = sky.stars[index - 1]
            assert star.y > previous.y
            for tick in range(0, 400, 25):
                assert star.radius / 2 < star.x_at(tick) < WIDTH - star.radius / 2
            for x, y, radius in sky.gaps[index].holes:
                for near in (previous, star):
                    distance = ((x - near.x) ** 2 + (y - near.y) ** 2) ** 0.5
                    assert distance > near.radius + near.amplitude + radius


@pytest.mark.parametrize(
    'taps, message',
    [
        ([], 'at least one tap'),
        ([1] * 5000, 'at least one tap'),
        # The second tap falls on the same tick as the first
        ([40, 0], 'share a tick'),
        # Letting go in open sky needs a spark, and the first few ticks do not allow one
        ([40, 2], 'needs a spark'),
        ([40, 100000], 'after the flight was over'),
    ],
)
def test_taps_nobody_could_have_made_are_refused(taps, message):
    with pytest.raises(InvalidFlight, match=message):
        replay(1, taps)


def test_waiting_on_the_first_star_does_not_start_the_clock():
    short, long = replay(FLIGHTS[0]['seed'], [1]), replay(FLIGHTS[0]['seed'], [1 + 10**9])
    assert short.tick < 1000 and long.tick < 1000
    assert MAX_TICKS > 1000
