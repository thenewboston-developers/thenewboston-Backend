"""Original tactics mined offline from legal games simulated with this app's chess engine.

Each row records a permanent ID, estimated difficulty, motif, first four FEN fields and
a UCI line. Mate searches checked every legal defense and required a unique fastest
move at every solver turn. Where several defenses last equally long, one is recorded.
The seed ratings reflect line length, competing checks and tactical features.
"""

from csv import reader
from pathlib import Path
from typing import NamedTuple


class Puzzle(NamedTuple):
    fen: str
    line: tuple[str, ...]
    rating: int
    theme: str

    @property
    def goal(self):
        return {1: 'Checkmate in one move', 3: 'Checkmate in two moves', 5: 'Checkmate in three moves'}[len(self.line)]

    @property
    def position(self):
        # Each attempt gets a fresh position. No puzzle is long enough for a repetition.
        placement, color, rights, target = self.fen.split()
        return {
            'board': [''.join('.' * int(c) if c.isdigit() else c for c in row) for row in placement.split('/')],
            'turn': 'white' if color == 'w' else 'black',
            'castling': '' if rights == '-' else rights,
            'en_passant': None if target == '-' else target,
            'halfmove': 0,
            'history': [],
        }


with Path(__file__).with_name('puzzles.csv').open(encoding='ascii', newline='') as source:
    PUZZLES = {
        key: Puzzle(fen, tuple(moves.split()), int(rating), theme) for key, rating, theme, fen, moves in reader(source)
    }
