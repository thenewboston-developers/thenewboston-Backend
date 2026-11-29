from collections import Counter
from dataclasses import replace

import pytest

from thenewboston.casino.fairness import FairRandom
from thenewboston.slots.rules import SLOTS_V3


class FixedRandom:
    def __init__(self, draw):
        self.draw = draw

    def below(self, bound):
        assert bound == 100000
        return self.draw


def test_all_draws_have_exact_probabilities_and_96_percent_return():
    counts = Counter()
    losing_lines = set()
    symbols = {
        1: 'cherry',
        2: 'lemon',
        5: 'bell',
        10: 'bar',
        25: 'star',
        50: 'diamond',
        100: 'seven',
        250: 'crown',
        1000: 'gold_seven',
    }
    for draw in range(100000):
        result = SLOTS_V3.outcome(FixedRandom(draw), {})
        assert result['draw'] == draw
        multiplier = result['multiplier']
        counts[multiplier] += 1
        assert SLOTS_V3.payout(7, result) == 7 * multiplier
        if multiplier:
            assert result['symbols'] == [symbols[multiplier]] * 3
        else:
            assert len(set(result['symbols'])) == 3
            losing_lines.add(tuple(result['symbols']))
    assert counts == {0: 68055, 1: 14000, 2: 12000, 5: 4000, 10: 1500, 25: 300, 50: 100, 100: 30, 250: 10, 1000: 5}
    assert sum(multiplier * count for multiplier, count in counts.items()) == 96000
    assert len(losing_lines) == 504


@pytest.mark.parametrize(
    'client_seed,expected',
    [
        ('test-client', {'draw': 56701, 'multiplier': 0, 'symbols': ['star', 'diamond', 'lemon']}),
        ('v3-win-25', {'draw': 99184, 'multiplier': 10, 'symbols': ['bar', 'bar', 'bar']}),
        ('v3-jackpot-48417', {'draw': 99996, 'multiplier': 1000, 'symbols': ['gold_seven'] * 3}),
    ],
)
def test_fairness_vectors_match_the_browser_verifier(client_seed, expected):
    random = FairRandom(
        server_seed='00' * 32,
        client_seed=client_seed,
        commitment_id='00000000-0000-0000-0000-000000000001',
        game='slots',
        rules_version=3,
    )
    assert SLOTS_V3.outcome(random, {}) == expected
    assert random.counter == 1


def test_catalog_and_installed_math_cover_the_larger_jackpot():
    SLOTS_V3.verify()
    assert (SLOTS_V3.version, SLOTS_V3.max_multiplier, SLOTS_V3.catalog_multiplier) == (3, 1000, 1000)
    assert SLOTS_V3.exposure({}, 5) == 4995
    table = SLOTS_V3.catalog_data(lambda multiplier: 5)['payout_table']
    assert [entry['multiplier'] for entry in table] == [0, 1, 2, 5, 10, 25, 50, 100, 250, 1000]
    assert table[-1]['probability'] == 1 / 20000
    assert sum(entry['probability'] for entry in table) == pytest.approx(1)
    assert sum(entry['multiplier'] * entry['probability'] for entry in table) == pytest.approx(0.96)
    with pytest.raises(ValueError, match='1000x'):
        replace(SLOTS_V3, max_multiplier=100).verify()
    with pytest.raises(ValueError, match='96%'):
        replace(SLOTS_V3, house_edge=0.03).verify()
