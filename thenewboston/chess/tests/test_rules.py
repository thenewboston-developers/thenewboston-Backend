import json

import pytest

from thenewboston.chess.rules import (
    apply_move,
    can_mate,
    generate_moves,
    in_check,
    initial_position,
    legal_moves,
    next_position,
    outcome,
)


def setup_position(fen_board, turn='white', rights=''):
    board = [''.join('.' * int(c) if c.isdigit() else c for c in row) for row in fen_board.split('/')]
    assert len(board) == 8 and all(len(row) == 8 for row in board)
    return {**initial_position(), 'board': board, 'turn': turn, 'castling': rights, 'history': []}


def play(*moves):
    position = initial_position()
    for move in moves:
        position, _ = apply_move(position, move)
    return position


def perft(position, depth):
    """Number of legal games of exactly this length, the standard chess move generation check."""
    if depth == 1:
        return len(legal_moves(position))
    return sum(perft(next_position(position, move), depth - 1) for move in generate_moves(position))


def test_reference_move_counts_include_castling_en_passant_and_promotion():
    assert perft(initial_position(), 3) == 8902
    kiwipete = setup_position('r3k2r/p1ppqpb1/bn2pnp1/3PN3/1p2P3/2N2Q1p/PPPBBPPP/R3K2R', rights='KQkq')
    assert perft(kiwipete, 3) == 97862
    assert perft(setup_position('8/2p5/3p4/KP5r/1R3p1k/8/4P1P1/8'), 4) == 43238
    assert perft(setup_position('rnbq1k1r/pp1Pbppp/2p5/8/2B5/8/PPP1NnPP/RNBQK2R', rights='KQ'), 3) == 62379


def test_opening_is_json_safe_and_immutable():
    original = initial_position()
    assert len(legal_moves(original)) == 20
    following, san = apply_move(original, 'e2e4')
    assert original == initial_position()
    assert following == json.loads(json.dumps(following))
    assert following['turn'] == 'black' and san == 'e4'
    assert following['board'][4] == '....P...'
    assert following['en_passant'] is None  # No Black pawn can capture it.
    for invalid in ('e2e5', 'a1a8', 'e2e4q', 'g8f6', 'e1g1', 'e2', '', None, [], True):
        with pytest.raises(ValueError, match='legal move'):
            apply_move(original, invalid)


def test_check_mate_and_stalemate():
    position = play('f2f3', 'e7e5', 'g2g4')
    position['halfmove'] = 99
    mate, san = apply_move(position, 'd8h4')
    assert san == 'Qh4#' and in_check(mate) and not legal_moves(mate)
    assert outcome(mate) == ('black', 'checkmate')  # Mate takes precedence over 50 moves.
    stalemate = setup_position('7k/5Q2/6K1/8/8/8/8/8', 'black')
    assert not in_check(stalemate) and not legal_moves(stalemate)
    assert outcome(stalemate) == (None, 'stalemate')


def test_castling_moves_both_pieces_and_burns_rights():
    position = setup_position('r3k2r/8/8/8/8/8/8/R3K2R', rights='KQkq')
    short, san = apply_move(position, 'e1g1')
    assert short['board'][7] == 'R....RK.' and short['castling'] == 'kq' and san == 'O-O'
    long, san = apply_move(short, 'e8c8')
    assert long['board'][0] == '..kr...r' and long['castling'] == '' and san == 'O-O-O'
    capture, san = apply_move(position, 'a1a8')
    assert san == 'Rxa8+' and capture['castling'] == 'Kk'


@pytest.mark.parametrize('rank', ['4r3', '5r2', '6r1'])
def test_cannot_castle_out_of_through_or_into_check(rank):
    position = setup_position(f'k7/{rank}/8/8/8/8/8/4K2R', rights='K')
    assert 'e1g1' not in legal_moves(position)


def test_en_passant_has_one_turn_and_cannot_uncover_check():
    position = play('e2e4', 'a7a6', 'e4e5', 'd7d5')
    assert position['en_passant'] == 'd6'
    captured, san = apply_move(position, 'e5d6')
    assert san == 'exd6' and captured['board'][2][3] == 'P' and captured['board'][3][3] == '.'
    waiting, _ = apply_move(position, 'g1f3')
    returned, _ = apply_move(waiting, 'g8f6')
    assert 'e5d6' not in legal_moves(returned)
    pinned = setup_position('7k/1p6/8/K1P4r/8/8/8/8', 'black')
    pinned, _ = apply_move(pinned, 'b7b5')
    assert 'c5b6' not in legal_moves(pinned) and pinned['en_passant'] is None


def test_promotion_requires_a_piece_and_includes_underpromotion():
    position = setup_position('7k/P7/8/8/8/8/7p/K7')
    assert {move for move in legal_moves(position) if move.startswith('a7a8')} == {f'a7a8{p}' for p in 'qrbn'}
    promoted, san = apply_move(position, 'a7a8q')
    assert san == 'a8=Q+' and promoted['board'][0][0] == 'Q'
    position['turn'] = 'black'
    promoted, san = apply_move(position, 'h2h1n')
    assert san == 'h1=N' and promoted['board'][7][7] == 'n'


def test_san_disambiguation_by_file_rank_and_both():
    position = setup_position('7k/8/8/8/8/1N6/8/KN3N2')
    assert apply_move(position, 'f1d2')[1] == 'Nfd2'
    assert apply_move(position, 'b3d2')[1] == 'N3d2'
    assert apply_move(position, 'b1d2')[1] == 'Nb1d2'


def test_repetition_includes_starting_position_and_halfmove_draw_resets_on_pawn_or_capture():
    cycle = ('g1f3', 'g8f6', 'f3g1', 'f6g8')
    assert outcome(play(*cycle)) == (None, '')
    assert outcome(play(*cycle, *cycle)) == (None, 'threefold_repetition')
    position = play('e2e4', 'd7d5')
    position['halfmove'] = 99
    assert outcome(apply_move(position, 'g1f3')[0]) == (None, 'fifty_move_rule')
    for move in ('e4e5', 'e4d5'):
        following, _ = apply_move(position, move)
        assert following['halfmove'] == 0 and len(following['history']) == 1


@pytest.mark.parametrize('rank', ['K7', 'KN6', 'KB6', 'KB1B4'])
def test_dead_positions_are_draws(rank):
    assert outcome(setup_position(f'7k/8/8/8/8/8/8/{rank}')) == (None, 'insufficient_material')


def test_possible_mate_depends_on_both_players_material():
    position = setup_position('7k/8/8/8/8/8/8/KNN5')
    assert can_mate(position, 'white') and not can_mate(position, 'black')
    assert outcome(position) == (None, '')
    same = setup_position('2b4k/8/8/8/8/8/8/KB6')
    assert outcome(same) == (None, 'insufficient_material')
    opposite = setup_position('1b5k/8/8/8/8/8/8/KB6')
    assert outcome(opposite) == (None, '')
