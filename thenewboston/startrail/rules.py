"""Versioned, deterministic boards and authoritative route scoring for Startrail.

There is no hidden information: a daily board is the same for everyone. The seeded
generator is for reproducibility, not security. Scores are always replayed from
the submitted route, and never accepted from a client-provided total.
"""

from datetime import date
from functools import lru_cache

RULES_VERSION = 1
SIZE = 6
START = 0
FINISH = SIZE * SIZE - 1
MOVE_BUDGET = 18
TOTAL_STARS = 8
MAX_SEED = 2**32 - 1


class RouteError(ValueError):
    pass


class BoardRandom:
    """Small specified PRNG so board generation does not depend on Python's version."""

    def __init__(self, seed):
        self.state = seed or 0x6D2B79F5

    def shuffle(self, values):
        for index in range(len(values) - 1, 0, -1):
            self.state ^= (self.state << 13) & MAX_SEED
            self.state ^= self.state >> 17
            self.state ^= (self.state << 5) & MAX_SEED
            self.state &= MAX_SEED
            other = self.state % (index + 1)
            values[index], values[other] = values[other], values[index]


def adjacent(first, second):
    first_row, first_column = divmod(first, SIZE)
    second_row, second_column = divmod(second, SIZE)
    return abs(first_row - second_row) + abs(first_column - second_column) == 1


def daily_seed(day: date):
    return int(day.strftime('%Y%m%d'))


def _distance_to_finish(cell):
    row, column = divmod(cell, SIZE)
    return SIZE - 1 - row + SIZE - 1 - column


def _solution(random):
    """Find an exact-budget trail, with bounded work and a valid fallback."""
    path = [START]
    visited = {START}
    expansions = 0

    def visit(cell):
        nonlocal expansions
        expansions += 1
        remaining = MOVE_BUDGET - len(path) + 1
        if cell == FINISH:
            return remaining == 0
        if remaining == 0 or _distance_to_finish(cell) > remaining or expansions > 5000:
            return False
        neighbors = [candidate for candidate in range(SIZE * SIZE) if adjacent(cell, candidate)]
        random.shuffle(neighbors)
        for candidate in neighbors:
            if candidate in visited:
                continue
            path.append(candidate)
            visited.add(candidate)
            if visit(candidate):
                return True
            visited.remove(candidate)
            path.pop()
        return False

    if visit(START):
        return path
    return [0, 1, 2, 3, 4, 5, 11, 10, 9, 8, 14, 20, 26, 25, 31, 32, 33, 34, 35]


@lru_cache(maxsize=512)
def _board_layout(seed):
    random = BoardRandom(seed)
    solution = _solution(random)
    available_stars = solution[1:-1]
    random.shuffle(available_stars)
    available_rocks = [cell for cell in range(SIZE * SIZE) if cell not in solution]
    random.shuffle(available_rocks)
    # Immutable cache entries cannot be changed by callers.
    return tuple(sorted(available_rocks[:7])), tuple(sorted(available_stars[:TOTAL_STARS]))


def make_board(seed):
    if type(seed) is not int or not 0 <= seed <= MAX_SEED:
        raise ValueError('Seed must be an unsigned 32-bit integer.')
    rocks, stars = _board_layout(seed)
    return {
        'seed': seed,
        'rules_version': RULES_VERSION,
        'size': SIZE,
        'start': START,
        'finish': FINISH,
        'move_budget': MOVE_BUDGET,
        'rocks': list(rocks),
        'stars': list(stars),
        'total_stars': TOTAL_STARS,
    }


def score_route(board, path):
    if not isinstance(path, list) or not 2 <= len(path) <= board['move_budget'] + 1:
        raise RouteError('A route must include launch and home within the move budget.')
    if any(type(cell) is not int or not 0 <= cell < board['size'] ** 2 for cell in path):
        raise RouteError('Every route cell must be a board index.')
    if path[0] != board['start'] or path[-1] != board['finish']:
        raise RouteError('Start at launch and finish at home.')
    if len(set(path)) != len(path):
        raise RouteError('A route cannot revisit a cell.')
    if set(path).intersection(board['rocks']):
        raise RouteError('A route cannot pass through an asteroid.')
    if any(not adjacent(first, second) for first, second in zip(path, path[1:])):
        raise RouteError('Move one square at a time, horizontally or vertically.')
    return {'stars': len(set(path).intersection(board['stars'])), 'moves': len(path) - 1}
