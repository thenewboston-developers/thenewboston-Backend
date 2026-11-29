from collections import Counter
from dataclasses import replace
from fractions import Fraction
from math import comb

import pytest

from thenewboston.casino.fairness import FairRandom
from thenewboston.plinko.rules import PLINKO_V2


class FixedRandom:
    def __init__(self, draw):
        self.draw = draw

    def below(self, bound):
        assert bound == 65536
        return self.draw


def test_all_sixteen_row_paths_have_exact_integer_payouts():
    counts = Counter()
    returned = 0
    payouts_for_five_tnb = [5000, 650, 130, 45, 20, 10, 1, 1, 1, 1, 1, 10, 20, 45, 130, 650, 5000]
    for draw in range(65536):
        result = PLINKO_V2.outcome(FixedRandom(draw), {})
        assert result['draw'] == draw
        assert result['path'] == [int(bit) for bit in f'{draw:016b}']
        assert result['slot'] == draw.bit_count()
        slot = result['slot']
        assert result['multiplier'] == payouts_for_five_tnb[slot] / 5
        payout = PLINKO_V2.payout(5, result)
        assert type(payout) is int
        assert payout == payouts_for_five_tnb[slot]
        assert PLINKO_V2.payout(10, result) == 2 * payout
        returned += payout
        counts[slot] += 1
    assert counts == {slot: comb(16, slot) for slot in range(17)}
    assert counts[0] + counts[16] == 2
    assert Fraction(returned, 65536 * 5) == Fraction(162163, 163840)
    assert 1 - PLINKO_V2.house_edge == returned / (65536 * 5)


@pytest.mark.parametrize('amount', [1, 4, 6, 24])
def test_fractional_return_requires_a_multiple_of_five(amount):
    with pytest.raises(ValueError, match='multiples of 5'):
        PLINKO_V2.validate_amount(amount)
    with pytest.raises(ValueError, match='multiples of 5'):
        PLINKO_V2.payout(amount, {'slot': 8})


@pytest.mark.parametrize('amount', [5, 10, 1000000000])
def test_valid_stakes_and_small_partial_returns_stay_exact(amount):
    PLINKO_V2.validate_amount(amount)
    assert PLINKO_V2.payout(amount, {'slot': 8}) == amount // 5
    assert type(PLINKO_V2.payout(amount, {'slot': 8})) is int


@pytest.mark.parametrize('configured,minimum', [(1, 5), (5, 5), (6, 10), (10, 10)])
def test_minimum_bet_rounds_up_to_a_playable_denomination(configured, minimum):
    assert PLINKO_V2.minimum_bet(configured) == minimum


@pytest.mark.parametrize('maximum,playable', [(4, 0), (5, 5), (9, 5), (10, 10)])
def test_catalog_rounds_maximum_down_and_publishes_all_pockets(maximum, playable):
    def maximum_bet(multiplier):
        assert multiplier == 1000
        return maximum

    catalog = PLINKO_V2.catalog_data(maximum_bet)
    assert (catalog['bet_increment'], catalog['max_bet'], catalog['rows']) == (5, playable, 16)
    assert [entry['multiplier'] for entry in catalog['payout_table']] == [
        1000,
        130,
        26,
        9,
        4,
        2,
        0.2,
        0.2,
        0.2,
        0.2,
        0.2,
        2,
        4,
        9,
        26,
        130,
        1000,
    ]
    assert sum(entry['probability'] for entry in catalog['payout_table']) == 1
    assert catalog['payout_table'][0]['probability'] == 1 / 65536


@pytest.mark.parametrize(
    'client_seed,expected',
    [
        (
            'test-client',
            {
                'draw': 5544,
                'path': [0, 0, 0, 1, 0, 1, 0, 1, 1, 0, 1, 0, 1, 0, 0, 0],
                'slot': 6,
                'multiplier': 0.2,
            },
        ),
        ('v2-edge-34163', {'draw': 0, 'path': [0] * 16, 'slot': 0, 'multiplier': 1000}),
    ],
)
def test_fairness_vectors_match_the_browser_verifier(client_seed, expected):
    random = FairRandom(
        server_seed='00' * 32,
        client_seed=client_seed,
        commitment_id='00000000-0000-0000-0000-000000000001',
        game='plinko',
        rules_version=2,
    )
    assert PLINKO_V2.outcome(random, {}) == expected
    assert random.counter == 1


def test_installed_math_covers_maximum_exposure():
    PLINKO_V2.verify()
    assert PLINKO_V2.exposure({}, 5) == 4995
    with pytest.raises(ValueError, match='house edge'):
        replace(PLINKO_V2, house_edge=0.01).verify()
    with pytest.raises(ValueError, match='1000x'):
        replace(PLINKO_V2, max_multiplier=50).verify()
