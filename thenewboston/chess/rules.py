"""Standard chess. The server stores rows a8..h1, uppercase White, lowercase Black.

Move requests use UCI (e2e4, a7a8n); the score sheet uses algebraic notation.
A position, including its reversible history, is plain JSON. Only apply_move()
accepts untrusted moves. Computer search uses the same move generator.
"""

from typing import NamedTuple

SQUARES = tuple(f'{file}{rank}' for rank in '87654321' for file in 'abcdefgh')
ROOK_RIGHTS = {0: 'q', 7: 'k', 56: 'Q', 63: 'K'}
DIAGONALS = ((1, 1), (-1, 1), (1, -1), (-1, -1))
STRAIGHTS = ((0, 1), (0, -1), (1, 0), (-1, 0))


def _rays(directions, distance=7):
    """Precompute paths from each square, stopping at the edge."""
    paths = []
    for square in range(64):
        rays = []
        for dr, dc in directions:
            row, column = divmod(square, 8)
            ray = []
            for _ in range(distance):
                row += dr
                column += dc
                if not (0 <= row < 8 and 0 <= column < 8):
                    break
                ray.append(8 * row + column)
            if ray:
                rays.append(tuple(ray))
        paths.append(rays)
    return paths


def _jumps(directions):
    return [tuple(ray[0] for ray in paths) for paths in _rays(directions, 1)]


BISHOP = _rays(DIAGONALS)
ROOK = _rays(STRAIGHTS)
QUEEN = [BISHOP[i] + ROOK[i] for i in range(64)]
KING = _jumps(DIAGONALS + STRAIGHTS)
KNIGHT = _jumps([(r * dr, c * dc) for r, c in DIAGONALS for dr, dc in [(1, 2), (2, 1)]])
PAWN = {True: _jumps(((-1, 1), (-1, -1))), False: _jumps(((1, 1), (1, -1)))}


class Move(NamedTuple):
    start: int
    end: int
    uci: str
    board: str  # Flat board after this legal move.


def opponent(side):
    return 'black' if side == 'white' else 'white'


def initial_position():
    board = ['rnbqkbnr', 'pppppppp', *['........'] * 4, 'PPPPPPPP', 'RNBQKBNR']
    position = {'board': board, 'turn': 'white', 'castling': 'KQkq', 'en_passant': None, 'halfmove': 0}
    position['history'] = [_key(position)]
    return position


def _key(position):
    return ''.join(position['board']) + position['turn'][0] + position['castling'] + (position['en_passant'] or '')


def _attacked(board, square, by_white):
    # Include pinned attackers: the king may not step onto a square they guard.
    pawn, knight, king, diagonals, straights = ('P', 'N', 'K', 'BQ', 'RQ') if by_white else ('p', 'n', 'k', 'bq', 'rq')
    for jumps, piece in ((PAWN[not by_white], pawn), (KNIGHT, knight), (KING, king)):
        for source in jumps[square]:
            if board[source] == piece:
                return True
    for rays, pieces in ((BISHOP, diagonals), (ROOK, straights)):
        for ray in rays[square]:
            for source in ray:
                if board[source] != '.':
                    if board[source] in pieces:
                        return True
                    break
    return False


def in_check(position):
    board = ''.join(position['board'])
    white = position['turn'] == 'white'
    return _attacked(board, board.index('K' if white else 'k'), not white)


def _castles(board, start, white, rights):
    if not rights or start != (60 if white else 4) or _attacked(board, start, not white):
        return
    for direction, right, offset in ((1, 'K', 3), (-1, 'Q', -4)):
        if (right if white else right.lower()) not in rights or board[start + offset] != ('R' if white else 'r'):
            continue
        if any(board[i] != '.' for i in range(start + direction, start + offset, direction)):
            continue
        # The ordinary legality check below tests the destination with the rook moved.
        if not _attacked(board, start + direction, not white):
            yield start + 2 * direction


def _targets(position, board, start, white):
    piece = board[start].upper()
    if piece == 'P':
        step = -8 if white else 8
        if board[start + step] == '.':
            yield start + step
            if start // 8 == (6 if white else 1) and board[start + 2 * step] == '.':
                yield start + 2 * step
        for end in PAWN[white][start]:
            if board[end] != '.' and board[end].isupper() != white or SQUARES[end] == position['en_passant']:
                yield end
    elif piece in 'NK':
        if piece == 'K':
            yield from _castles(board, start, white, position['castling'])
        for end in (KNIGHT if piece == 'N' else KING)[start]:
            if board[end] == '.' or board[end].isupper() != white:
                yield end
    else:
        for ray in {'B': BISHOP, 'R': ROOK, 'Q': QUEEN}[piece][start]:
            for end in ray:
                if board[end] == '.':
                    yield end
                else:
                    if board[end].isupper() != white:
                        yield end
                    break


def generate_moves(position):
    board = ''.join(position['board'])
    white = position['turn'] == 'white'
    king = board.index('K' if white else 'k')
    for start, piece in enumerate(board):
        if piece == '.' or piece.isupper() != white:
            continue
        for end in _targets(position, board, start, white):
            after = list(board)
            after[start] = '.'
            after[end] = piece
            if piece in 'Pp' and board[end] == '.' and start % 8 != end % 8:
                after[start // 8 * 8 + end % 8] = '.'  # En passant.
            if start == king and abs(end - start) == 2:
                rook = start + (3 if end > start else -4)
                after[(start + end) // 2] = after[rook]
                after[rook] = '.'
            if _attacked(after, end if start == king else king, not white):
                continue
            uci = SQUARES[start] + SQUARES[end]
            if piece in 'Pp' and end // 8 in (0, 7):
                for promotion in 'qrbn':
                    after[end] = promotion.upper() if white else promotion
                    yield Move(start, end, uci + promotion, ''.join(after))
            else:
                yield Move(start, end, uci, ''.join(after))


def legal_moves(position):
    return [move.uci for move in generate_moves(position)]


def next_position(position, move):
    """Advance a generated legal move, without mutating the input."""
    start, end, _, board = move
    before = ''.join(position['board'])
    piece = before[start]
    rights = position['castling']
    if piece in 'Kk':
        rights = ''.join(right for right in rights if right.isupper() != piece.isupper())
    for corner in (start, end):
        if corner in ROOK_RIGHTS:
            rights = rights.replace(ROOK_RIGHTS[corner], '')
    reset = piece in 'Pp' or before[end] != '.'
    following = {
        'board': [board[i : i + 8] for i in range(0, 64, 8)],
        'turn': opponent(position['turn']),
        'castling': rights,
        'en_passant': None,
        'halfmove': 0 if reset else position['halfmove'] + 1,
    }
    if piece in 'Pp' and abs(end - start) == 16:
        # Only a *legal* en passant opportunity distinguishes repetitions.
        target = (start + end) // 2
        if any(board[i] == piece.swapcase() for i in PAWN[piece.isupper()][target]):
            following['en_passant'] = SQUARES[target]
            if not any(m.end == target and board[m.start] == piece.swapcase() for m in generate_moves(following)):
                following['en_passant'] = None
    # A lost right, pawn advance or capture rules out every earlier repetition.
    history = [] if reset or rights != position['castling'] else position['history']
    following['history'] = [*history, _key(following)]
    return following


def _notation(position, move, moves, following):
    board = ''.join(position['board'])
    piece = board[move.start].upper()
    source, target, promotion = move.uci[:2], move.uci[2:4], move.uci[4:]
    capture = board[move.end] != '.' or (piece == 'P' and source[0] != target[0])
    if piece == 'K' and abs(move.start - move.end) == 2:
        text = 'O-O' if move.end > move.start else 'O-O-O'
    else:
        if piece == 'P':
            text = source[0] if capture else ''
        else:
            text = piece
            others = [
                m.uci[:2]
                for m in moves
                if m.end == move.end and m.start != move.start and board[m.start].upper() == piece
            ]
            if others:
                if all(s[0] != source[0] for s in others):
                    text += source[0]
                elif all(s[1] != source[1] for s in others):
                    text += source[1]
                else:
                    text += source
        text += ('x' if capture else '') + target
        if promotion:
            text += '=' + promotion.upper()
    if in_check(following):
        text += '+' if next(generate_moves(following), None) else '#'
    return text


def apply_move(position, move):
    """Validate a UCI move and return (new position, standard algebraic notation)."""
    moves = list(generate_moves(position))
    for candidate in moves:
        if candidate.uci == move:
            following = next_position(position, candidate)
            return following, _notation(position, candidate, moves, following)
    raise ValueError('That is not a legal move.')


def can_mate(position, side):
    """Sufficient material for a possible mate, including help from opposing pieces."""
    board = ''.join(position['board'])
    own = board if side == 'white' else board.swapcase()
    if 'P' in own or 'R' in own or 'Q' in own:
        return True
    if 'N' in own:
        return own.count('N') > 1 or any(piece in own for piece in 'Bprnb')
    if 'B' in own:
        colors = {(i // 8 + i % 8) % 2 for i, piece in enumerate(own) if piece in 'Bb'}
        return len(colors) > 1 or 'n' in own or 'p' in own
    return False


def draw_reason(position):
    """Automatically settle claimable draws on this platform."""
    if not can_mate(position, 'white') and not can_mate(position, 'black'):
        return 'insufficient_material'
    if position['halfmove'] >= 100:
        return 'fifty_move_rule'
    history = position['history']
    if history and history.count(history[-1]) >= 3:
        return 'threefold_repetition'
    return ''


def outcome(position):
    """Return (winner, reason), with an empty reason while play continues."""
    if not next(generate_moves(position), None):
        if in_check(position):
            return opponent(position['turn']), 'checkmate'
        return None, 'stalemate'
    return None, draw_reason(position)
