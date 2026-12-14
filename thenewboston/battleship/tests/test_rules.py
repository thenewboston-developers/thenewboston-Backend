from copy import deepcopy
from random import Random

import pytest

from thenewboston.battleship.ai import choose_shot
from thenewboston.battleship.rules import SHIP_LENGTHS, random_fleet, resolve_shot, ship_cells, validate_fleet


def fleet():
    return [
        {'id': ship_id, 'row': row * 2, 'column': 0, 'orientation': 'horizontal'}
        for row, ship_id in enumerate(SHIP_LENGTHS)
    ]


@pytest.mark.parametrize('seed', range(20))
def test_random_fleets_have_exactly_seventeen_non_overlapping_squares(seed):
    ships = random_fleet(Random(seed))
    assert validate_fleet(ships) == ships
    assert len({cell for ship in ships for cell in ship_cells(ship)}) == 17


@pytest.mark.parametrize('change', ['duplicate', 'overlap', 'bounds', 'short', 'diagonal', 'bad_id', 'boolean'])
def test_bad_placements_rejected(change):
    ships = fleet()
    if change == 'duplicate':
        ships[1]['id'] = ships[0]['id']
    elif change == 'overlap':
        ships[1]['row'] = 0
    elif change == 'bounds':
        ships[0]['column'] = 9
    elif change == 'short':
        ships.pop()
    elif change == 'diagonal':
        ships[0]['orientation'] = 'diagonal'
    elif change == 'bad_id':
        ships[0]['id'] = []
    else:
        ships[0]['row'] = True
    with pytest.raises(ValueError):
        validate_fleet(ships)


def test_hit_does_not_reveal_ship_identity_and_last_hit_sinks():
    shots = []
    ships = fleet()
    for row, column in ship_cells(ships[0]):
        shot, won = resolve_shot(ships, shots, row, column)
        shots.append(shot)
        assert not won
        if column < 4:
            assert shot == {'row': row, 'column': column, 'result': 'hit'}
        else:
            assert shot['result'] == 'sunk'
            assert shot['ship_id'] == 'carrier'
    with pytest.raises(ValueError):
        resolve_shot(ships, shots, 0, 0)


@pytest.mark.parametrize('difficulty', ['easy', 'normal', 'hard'])
def test_computer_completes_a_game_using_only_public_observations(difficulty):
    ships = random_fleet(Random(72))
    shots, revealed = [], []
    for _ in range(100):
        row, column = choose_shot(deepcopy(shots), deepcopy(revealed), difficulty, Random(len(shots)))
        shot, won = resolve_shot(ships, shots, row, column)
        shots.append(shot)
        if shot['result'] == 'sunk':
            revealed.append(next(ship for ship in ships if ship['id'] == shot['ship_id']))
        if won:
            break
    assert won
    assert len({(shot['row'], shot['column']) for shot in shots}) == len(shots)
    assert len(revealed) == 5


def test_normal_ai_hunts_next_to_observed_hits():
    shots = [{'row': 4, 'column': 4, 'result': 'hit'}, {'row': 3, 'column': 4, 'result': 'miss'}]
    assert choose_shot(shots, [], 'normal', Random(1)) in {(5, 4), (4, 3), (4, 5)}


@pytest.mark.parametrize(('center', 'count'), [((0, 0), 1), ((1, 1), 6), ((0, 2), 2), ((9, 9), 0)])
def test_fifth_scan_counts_neighbors_including_found_fish_but_excluding_the_center(center, count):
    ships = fleet()
    scans = []
    for row, column in [(0, 1), (9, 8), (8, 8), (7, 8)]:
        scan, _ = resolve_shot(ships, scans, row, column)
        assert 'nearby' not in scan
        scans.append(scan)
    with pytest.raises(ValueError, match='already scanned'):
        resolve_shot(ships, scans, 0, 1)
    pulse, _ = resolve_shot(ships, scans, *center)
    assert pulse == {
        'row': center[0],
        'column': center[1],
        'result': 'hit' if center[0] == 0 else 'miss',
        'nearby': count,
    }
    following, _ = resolve_shot(ships, [*scans, pulse], 9, 0)
    assert 'nearby' not in following


@pytest.mark.parametrize('difficulty', ['normal', 'hard'])
def test_computer_uses_pulse_and_known_fish_to_identify_a_remaining_neighbor(difficulty):
    scans = [
        {'row': 0, 'column': 1, 'result': 'hit'},
        {'row': 1, 'column': 1, 'result': 'miss'},
        {'row': 0, 'column': 0, 'result': 'hit', 'nearby': 2},
    ]
    assert choose_shot(scans, [], difficulty) == (1, 0)
