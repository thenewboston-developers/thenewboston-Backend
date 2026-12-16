"""Persistent uranium odds and schedule-independent hourly rolls."""

from thenewboston.tribes import uranium


def test_odds_have_base_level_rates_and_capped_bad_luck_protection():
    assert uranium.odds({})['chance_per_hour'] == 0.05
    assert uranium.odds({})['expected_hours'] == 20
    assert uranium.odds({}, level=1)['chance_per_hour'] == 0.10
    assert uranium.odds({}, level=5)['chance_per_hour'] == 0.30
    assert uranium.odds({'uranium_empty_hours': 3})['chance_per_hour'] == 0.08
    assert uranium.odds({'uranium_empty_hours': 200})['chance_per_hour'] == 1


def test_no_roll_before_full_hour_empty_hours_increase_odds_and_find_resets(monkeypatch):
    seen = []

    def lose(seed, identity, number, chance):
        seen.append((number, chance))
        return False

    monkeypatch.setattr(uranium, 'roll', lose)
    tracker = {}
    assert not uranium.advance(tracker, 1800, seed='a', identity='b')
    assert not seen
    assert not uranium.advance(tracker, 1800, seed='a', identity='b')
    assert seen == [(0, 0.05)]
    assert uranium.odds(tracker)['chance_per_hour'] == 0.06
    assert not uranium.advance(tracker, 3600, seed='a', identity='b')
    assert seen[-1] == (1, 0.06)
    monkeypatch.setattr(uranium, 'roll', lambda *args: True)
    assert uranium.advance(tracker, 3600, seed='a', identity='b')
    assert uranium.odds(tracker)['chance_per_hour'] == 0.05
    assert tracker['uranium_rolls'] == 3


def test_hourly_and_frequent_catchup_produce_identical_discoveries():
    hourly, frequent = {}, {}
    hourly_finds = frequent_finds = 0
    for _ in range(100):
        hourly_finds += uranium.advance(hourly, 3600, seed='private-test', identity='mine:3', level=3)
        for _ in range(12):
            frequent_finds += uranium.advance(frequent, 300, seed='private-test', identity='mine:3', level=3)
    assert hourly == frequent
    assert hourly_finds == frequent_finds
    assert 0 < hourly_finds < 100
