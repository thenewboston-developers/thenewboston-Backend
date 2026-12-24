from datetime import date, timedelta

import pytest

from thenewboston.startrail.rules import (
    FINISH,
    MAX_SEED,
    MOVE_BUDGET,
    SIZE,
    START,
    TOTAL_STARS,
    BoardRandom,
    RouteError,
    _solution,
    daily_seed,
    make_board,
    score_route,
)

DAY = date(2026, 12, 24)
FULL_PATH = [0, 6, 7, 13, 12, 18, 24, 25, 31, 32, 26, 27, 28, 22, 16, 17, 23, 29, 35]
SHORT_PATH = [0, 1, 7, 8, 14, 15, 16, 17, 23, 29, 35]


def test_version_one_board_is_stable_and_does_not_expose_solution():
    board = make_board(daily_seed(DAY))
    assert board == {
        'seed': 20261224,
        'rules_version': 1,
        'size': 6,
        'start': 0,
        'finish': 35,
        'move_budget': 18,
        'rocks': [2, 3, 4, 9, 10, 11, 20],
        'stars': [6, 7, 18, 23, 25, 27, 31, 32],
        'total_stars': 8,
    }
    assert score_route(board, FULL_PATH) == {'stars': 8, 'moves': 18}
    assert score_route(board, SHORT_PATH) == {'stars': 2, 'moves': 10}


def test_a_year_of_daily_boards_has_valid_full_star_routes_and_variety():
    layouts = set()
    for offset in range(366):
        seed = daily_seed(DAY - timedelta(days=offset))
        board = make_board(seed)
        solution = _solution(BoardRandom(seed))
        assert score_route(board, solution) == {'stars': TOTAL_STARS, 'moves': MOVE_BUDGET}
        assert len(board['rocks']) == len(set(board['rocks'])) == 7
        assert len(board['stars']) == len(set(board['stars'])) == TOTAL_STARS
        assert not set(board['rocks']).intersection(board['stars'])
        assert not set(board['rocks']).intersection({START, FINISH})
        assert START not in board['stars'] and FINISH not in board['stars']
        assert all(0 <= cell < SIZE * SIZE for cell in board['stars'] + board['rocks'])
        layouts.add((tuple(board['rocks']), tuple(board['stars'])))
    assert len(layouts) >= 360


@pytest.mark.parametrize('seed', [0, 1, MAX_SEED, 20260101, 20260228])
def test_practice_boundaries_have_a_valid_solution_and_cache_is_not_mutable(seed):
    board = make_board(seed)
    assert score_route(board, _solution(BoardRandom(seed)))['stars'] == TOTAL_STARS
    board['stars'].clear()
    board['rocks'].clear()
    assert len(make_board(seed)['stars']) == TOTAL_STARS
    assert len(make_board(seed)['rocks']) == 7


@pytest.mark.parametrize('seed', [-1, MAX_SEED + 1, True, '123', None, 1.5])
def test_seed_rejects_wrong_types_and_out_of_range_values(seed):
    with pytest.raises(ValueError):
        make_board(seed)


@pytest.mark.parametrize(
    'path',
    [
        None,
        {},
        [],
        [0],
        [0, 35],  # teleport
        [6, 12, 18, 24, 30, 31, 32, 33, 34, 35],  # missing launch
        SHORT_PATH[:-1],  # did not arrive home
        [0, 1, 2, 8, 14, 20, 26, 32, 33, 34, 35],  # asteroids
        [0, 1, 7, 1, *SHORT_PATH[2:]],  # revisit
        [0, 1, 7, 6, 5, 11, 17, 23, 29, 35],  # wrap at row edge
        [False, *SHORT_PATH[1:]],
        [0.0, *SHORT_PATH[1:]],
        ['0', *SHORT_PATH[1:]],
        [0, -1, *SHORT_PATH[1:]],
        [0, 36, *SHORT_PATH[1:]],
        [*FULL_PATH[:-1], 34, 33, 35],  # too many moves
    ],
)
def test_routes_are_fully_replayed(path):
    with pytest.raises(RouteError):
        score_route(make_board(daily_seed(DAY)), path)


def test_route_search_respects_constraints_with_adversarial_ordering():
    class NoShuffle:
        @staticmethod
        def shuffle(values):
            values.sort(reverse=True)

    path = _solution(NoShuffle())
    assert len(path) == MOVE_BUDGET + 1
    assert len(set(path)) == len(path)
    assert path[0] == START and path[-1] == FINISH
    assert all(
        abs(first // SIZE - second // SIZE) + abs(first % SIZE - second % SIZE) == 1
        for first, second in zip(path, path[1:])
    )
