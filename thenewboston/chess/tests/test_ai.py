from random import Random

import pytest

from thenewboston.chess import ai
from thenewboston.chess.rules import apply_move, initial_position, legal_moves


@pytest.mark.parametrize('level', ai.DIFFICULTIES)
def test_computer_only_returns_legal_moves(level):
    position = initial_position()
    rng = Random(23)
    for _ in range(4):
        move = ai.choose_move(position, level, rng)
        assert move in legal_moves(position)
        position, _ = apply_move(position, move)


def test_randomness_and_level_validation():
    position = initial_position()
    assert len({ai.choose_move(position, 'easy', Random(seed)) for seed in range(20)}) > 1
    with pytest.raises(ValueError, match='difficulty'):
        ai.choose_move(position, 'expert')


@pytest.mark.parametrize('level', ['normal', 'hard'])
def test_thinking_levels_take_immediate_mate_and_stop(level):
    position = initial_position()
    for move in ('f2f3', 'e7e5', 'g2g4'):
        position, _ = apply_move(position, move)
    assert ai.choose_move(position, level, Random(2)) == 'd8h4'
    mate, _ = apply_move(position, 'd8h4')
    with pytest.raises(ValueError, match='no legal moves'):
        ai.choose_move(mate, level)


def test_search_budget_exhaustion_keeps_a_legal_move(monkeypatch):
    position = initial_position()
    monkeypatch.setattr(ai, 'MAX_NODES', 21)
    assert ai.choose_move(position, 'hard', Random(9)) in legal_moves(position)
