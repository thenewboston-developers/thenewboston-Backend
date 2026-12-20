"""Rated puzzle play, guest practice, and private history through the HTTP API."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import connections
from django.utils import timezone

from thenewboston.chess.models import ChessPuzzleAttempt, ChessRating, ChessRatingEvent
from thenewboston.chess.puzzle_bank import PUZZLES
from thenewboston.chess.ratings import rate_puzzle

from .test_matches import act, guest, player, start

pytestmark = pytest.mark.django_db
PROGRESS = '/api/chess/progress'
PUZZLES_URL = '/api/chess/puzzles'


def open_board(client, advance=False):
    response = client.post(PUZZLES_URL, {'next': advance})
    assert response.status_code == 200, response.data
    return response.data


def play(client, board, move):
    return client.post(f'{PUZZLES_URL}/{board["id"]}/move', {'ply': board['ply'], 'move': move})


def test_only_owner_can_resume_or_move_and_guests_can_practice(bucky, dmitry):
    member, visitor = player(bucky), guest()
    assert player().post(PUZZLES_URL, {}).status_code in (401, 403)
    board = open_board(member)
    assert board['rated'] and board['rating'] == 1200 and board['delta'] is None
    assert board['solution'] is None and not board['theme']
    assert board == open_board(member, advance=True)
    for client in (player(dmitry), visitor):
        assert play(client, board, 'reveal').status_code == 404
    practice = open_board(visitor)
    assert not practice['rated'] and practice == open_board(visitor)
    assert play(member, practice, 'reveal').status_code == 404
    assert play(guest(), practice, 'reveal').status_code == 404
    result = play(visitor, practice, 'reveal').data
    assert result['status'] == 'missed' and result['delta'] is None
    assert result['solution'][-1]['san'].endswith('#')
    assert visitor.get(PROGRESS).status_code == 401
    assert not ChessRatingEvent.objects.exists()


def test_multi_move_puzzle_auto_reply_and_stale_requests(bucky):
    client = player(bucky)
    key = next(key for key, puzzle in PUZZLES.items() if len(puzzle.line) == 5)
    line = PUZZLES[key].line
    ChessPuzzleAttempt.objects.create(user=bucky, puzzle_id=key)
    board = open_board(client)
    assert play(client, board, 'a1a1').status_code == 400
    assert play(client, board, 'invalid').status_code == 400
    assert play(client, {**board, 'ply': 4}, line[4]).status_code == 409
    assert play(client, board, line[0]).status_code == 200
    assert play(client, board, line[0]).status_code == 409
    board = open_board(client)
    assert board['position']['move'] == line[1] and board['ply'] == 2
    board = play(client, board, line[2]).data
    assert board['status'] == 'active' and board['solution'] is None
    assert board['position']['move'] == line[3] and board['ply'] == 4
    assert not ChessRatingEvent.objects.exists()
    solved = play(client, board, line[4]).data
    assert solved['status'] == 'solved' and solved['rating'] == 1200 + solved['delta'] > 1200
    assert solved['training'] == {'streak': 1, 'best_streak': 1, 'solved_today': 1, 'daily_goal': 5}
    assert [pos['move'] for pos in solved['solution']] == [None, *line]
    assert solved['position'] == solved['solution'][-1] and solved['position']['san'].endswith('#')
    for index in [0, 2, 4]:
        assert line[index] in solved['solution'][index]['legal_moves']
    assert play(client, board, 'reveal').data == solved == open_board(client)
    assert open_board(client, advance=True)['id'] != solved['id']
    assert play(client, board, line[4]).status_code == 404
    assert ChessRatingEvent.objects.count() == 1


@pytest.mark.parametrize('reveal', [True, False])
def test_first_wrong_move_or_reveal_is_a_loss_and_retry_cannot_score(bucky, reveal):
    client = player(bucky)
    board = open_board(client)
    key = ChessPuzzleAttempt.objects.get(user=bucky).puzzle_id
    correct = PUZZLES[key].line[0]
    move = 'reveal' if reveal else next(m for m in board['position']['legal_moves'] if m != correct)
    missed = play(client, board, move).data
    assert missed['status'] == 'missed' and missed['delta'] < 0
    assert missed['position'] == board['position']
    assert missed['solution'][1]['move'] == correct
    assert play(client, board, correct).data == missed
    assert ChessRating.objects.get(user=bucky).games == 1
    assert open_board(client, advance=True)['rating'] == missed['rating']
    assert ChessPuzzleAttempt.objects.get(user=bucky).puzzle_id != key


def test_adaptive_difficulty_and_practice_after_exhaustion(bucky):
    client = player(bucky)
    easiest, nearest, hardest = (
        min(PUZZLES, key=lambda key: abs(PUZZLES[key].rating - goal)) for goal in (700, 1200, 2000)
    )
    with (
        patch('thenewboston.chess.puzzles.PUZZLES', {k: PUZZLES[k] for k in [easiest, nearest, hardest]}),
        patch('thenewboston.chess.puzzles.choice', side_effect=lambda choices: choices[0]),
    ):
        board = open_board(client)
        assert board['difficulty'] == PUZZLES[nearest].rating
        for _ in range(3):
            assert board['rated']
            play(client, board, 'reveal')
            board = open_board(client, advance=True)
        assert not board['rated']
        assert play(client, board, 'reveal').data['delta'] is None
        assert ChessRating.objects.get(user=bucky).games == 3


def test_progress_is_private_with_daily_close_recent_results_and_streaks(bucky, dmitry):
    client = player(bucky)
    empty = client.get(PROGRESS)
    assert empty.status_code == 200 and 'no-store' in empty['Cache-Control']
    assert set(empty.data['pools']) == {'blitz', 'rapid', 'classical', 'puzzles'}
    assert all(pool['rating'] == 1200 and not pool['history'] for pool in empty.data['pools'].values())
    game = start(client, dmitry, time_limit_seconds=300)
    act(player(dmitry), game, 'resign')
    yesterday = timezone.now() - timedelta(days=1)
    keys = list(PUZZLES)[:15]
    for i, key in enumerate(keys):
        outcome = rate_puzzle(bucky, key, 1200, i != 12)
        if i < 10:
            ChessRatingEvent.objects.filter(pk=outcome.pk).update(created_date=yesterday)
    data = client.get(PROGRESS).data
    assert data['training'] == {'streak': 2, 'best_streak': 12, 'solved_today': 4, 'daily_goal': 5}
    blitz = data['pools']['blitz']
    assert blitz['games'] == blitz['wins'] == 1 and blitz['rating'] == blitz['peak'] == 1224
    last = blitz['recent'][0]
    assert last['opponent'] == dmitry.username and last['opponent_rating'] == 1200 and last['match_id'] == game['id']
    puzzles = data['pools']['puzzles']
    assert puzzles['games'] == 15 and puzzles['wins'] == 14 and puzzles['losses'] == 1 and not puzzles['draws']
    assert len(puzzles['history']) == 2 and len(puzzles['recent']) == 12
    assert puzzles['history'][0]['date'] == yesterday
    assert puzzles['history'][1]['rating'] == puzzles['recent'][0]['rating'] == puzzles['rating']
    assert puzzles['recent'][0]['opponent'] == PUZZLES[keys[-1]].theme
    other = player(dmitry).get(PROGRESS).data
    assert other['pools']['blitz']['recent'][0]['opponent'] == bucky.username
    assert other['pools']['puzzles'] == empty.data['pools']['puzzles']


@pytest.mark.django_db(transaction=True)
def test_concurrent_puzzle_submission_records_exactly_one_result(bucky):
    client = player(bucky)
    key = next(key for key, puzzle in PUZZLES.items() if len(puzzle.line) == 1)
    ChessPuzzleAttempt.objects.create(user=bucky, puzzle_id=key)
    board = open_board(client)
    barrier = Barrier(2)

    def submit(move):
        try:
            barrier.wait(timeout=5)
            return play(player(bucky), board, move).data
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(submit, PUZZLES[key].line[0])
        second = executor.submit(submit, 'reveal')
        assert first.result(timeout=15) == second.result(timeout=15)
    assert ChessRatingEvent.objects.count() == 1
    assert ChessRating.objects.get(user=bucky).games == 1
