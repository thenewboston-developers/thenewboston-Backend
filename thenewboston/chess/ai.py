"""A local chess opponent with a fixed work budget per worker task."""

from random import SystemRandom

from .rules import draw_reason, generate_moves, in_check, next_position

DIFFICULTIES = ('easy', 'normal', 'hard')
MAX_NODES = 6000
MATE = 100000
VALUES = {'P': 100, 'N': 320, 'B': 330, 'R': 500, 'Q': 900, 'K': 0, '.': 0}


def _square_bonus(piece, square):
    """Develop minor pieces, contest the center, advance pawns and shelter the king."""
    row, file = divmod(square, 8)
    center = min(row, 7 - row) + min(file, 7 - file)
    if piece == 'P':
        return 5 * (6 - row) + (18 if file in (3, 4) and row <= 4 else 0)
    if piece in 'NB':
        return (7 if piece == 'N' else 4) * center - (10 if row == 7 else 0)
    if piece == 'K':
        return 35 if row == 7 and file in (2, 6) else -5 * center
    return 0


# White's scores by piece and square. Mirror and negate for Black.
SCORES = {
    piece: [value + _square_bonus(piece, i) for i in range(64)] for piece, value in VALUES.items() if piece != '.'
}
SCORES.update({piece.lower(): [-scores[i ^ 56] for i in range(64)] for piece, scores in SCORES.items()})


def _evaluate(position):
    board = ''.join(position['board'])
    score = sum(SCORES[piece][i] for i, piece in enumerate(board) if piece != '.')
    return score if position['turn'] == 'white' else -score


def _ordered(position, moves):
    """Try promotions and captures of valuable pieces early for alpha-beta cutoffs."""
    board = ''.join(position['board'])

    def priority(move):
        captured = VALUES[board[move.end].upper()]
        promoted = VALUES[move.uci[-1].upper()] if len(move.uci) == 5 else 0
        return 10 * (captured + promoted) - (VALUES[board[move.start].upper()] if captured else 0)

    return sorted(moves, key=priority, reverse=True)


class _SearchLimit(Exception):
    pass


def _search(position, depth, alpha, beta, budget):
    if next(budget, None) is None:
        raise _SearchLimit
    moves = generate_moves(position)
    if depth == 0:
        if next(moves, None):
            return 0 if draw_reason(position) else _evaluate(position)
    else:
        candidates = _ordered(position, moves)
        if candidates:
            if draw_reason(position):
                return 0
            best = -2 * MATE
            for move in candidates:
                score = -_search(next_position(position, move), depth - 1, -beta, -alpha, budget)
                best = max(best, score)
                alpha = max(alpha, best)
                if alpha >= beta:
                    break
            return best
    # Prefer a quicker mate and hold out longer when facing one.
    return -MATE - depth if in_check(position) else 0


def choose_move(position, difficulty='normal', rng=None):
    """Easy chooses randomly. Normal looks one reply ahead. Hard deepens while budget permits."""
    if difficulty not in DIFFICULTIES:
        raise ValueError('Unknown computer difficulty.')
    moves = list(generate_moves(position))
    if not moves or draw_reason(position):
        raise ValueError('There are no legal moves.')
    rng = rng or SystemRandom()
    if difficulty == 'easy':
        return rng.choice(moves).uci

    rng.shuffle(moves)
    moves = _ordered(position, moves)
    budget = iter(range(MAX_NODES))
    best = moves[0]
    for depth in range(1, 3 if difficulty == 'normal' else 5):
        alpha = -2 * MATE
        try:
            for move in moves:
                score = -_search(next_position(position, move), depth - 1, -2 * MATE, -alpha, budget)
                if score > alpha:
                    alpha, candidate = score, move
        except _SearchLimit:
            break  # Keep the best move from the last fully searched depth.
        best = candidate
        if alpha >= MATE:
            break
        moves.remove(best)
        moves.insert(0, best)
    return best.uci
