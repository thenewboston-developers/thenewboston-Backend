from pathlib import Path

from thenewboston.chess.puzzle_bank import PUZZLES
from thenewboston.chess.rules import apply_move, in_check, opponent, outcome


def test_puzzle_ids_and_positions_are_unique():
    rows = Path(__file__).parents[1].joinpath('puzzles.csv').read_text(encoding='ascii').splitlines()
    assert len(rows) == len(PUZZLES) == len({puzzle.fen for puzzle in PUZZLES.values()})
    assert {puzzle.position['turn'] for puzzle in PUZZLES.values()} == {'black', 'white'}
    assert {len(puzzle.line) for puzzle in PUZZLES.values()} == {1, 3, 5}


def test_every_puzzle_line_is_legal_and_delivers_the_promised_mate():
    for key, puzzle in PUZZLES.items():
        position = puzzle.position
        solver = position['turn']
        assert puzzle.rating > 0 and puzzle.theme and puzzle.goal, key
        assert not in_check({**position, 'turn': opponent(solver)}), key
        for move in puzzle.line:
            position, _ = apply_move(position, move)
        assert outcome(position) == (solver, 'checkmate'), key
