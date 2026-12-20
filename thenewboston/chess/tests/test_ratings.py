"""Chess rating history, settlement, and isolation between pools."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from thenewboston.chess.models import ChessMatch, ChessRating, ChessRatingEvent
from thenewboston.chess.ratings import rate_puzzle
from thenewboston.chess.tasks import sweep_chess_matches

from .test_matches import BASE, act, create, move, player, start

pytestmark = pytest.mark.django_db


def test_checkmate_and_rematch_preserve_both_players_results(bucky, dmitry):
    white, black = player(bucky), player(dmitry)
    match = start(white, dmitry, time_limit_seconds=600)
    assert match['ratings']['white'] == {'rating': 1200, 'delta': None}
    for client, uci in [(white, 'f2f3'), (black, 'e7e5'), (white, 'g2g4'), (black, 'd8h4')]:
        match = move(client, match, uci)
    assert match['ratings'] == {
        'pool': 'rapid',
        'white': {'rating': 1176, 'delta': -24},
        'black': {'rating': 1224, 'delta': 24},
    }
    assert act(white, match, 'resign').status_code == 409
    rematch = act(white, match, 'rematch').data
    assert rematch['ratings']['black'] == {'rating': 1176, 'delta': None}
    rematch = act(black, rematch, 'accept').data
    result = act(black, rematch, 'resign').data
    assert result['ratings']['black']['delta'] > 24  # The lower-rated player won.
    assert ChessRatingEvent.objects.count() == 4
    assert ChessRatingEvent.objects.get(user=dmitry, match_id=rematch['id']).opponent_rating == 1176
    assert ChessRating.objects.get(user=dmitry).peak == 1224
    assert white.get(f'{BASE}/{match["id"]}').data['ratings'] == match['ratings']
    with CaptureQueriesContext(connection) as queries:
        listed = player().get(BASE, {'status': 'finished'}).data['results']
    assert len([query for query in queries if 'chess_chessratingevent' in query['sql']]) == 1
    assert [game['ratings'] for game in listed] == [result['ratings'], match['ratings']]


def test_time_controls_and_puzzles_have_independent_histories(bucky, dmitry):
    host = player(bucky)
    for seconds in [300, 600, 900, 1800]:
        match = start(host, dmitry, color='black', time_limit_seconds=seconds)
        assert act(host, match, 'resign').status_code == 200
    rate_puzzle(bucky, 'p1', 1200, True)
    assert dict(ChessRating.objects.filter(user=bucky).values_list('pool', 'games')) == {
        'blitz': 1,
        'rapid': 2,
        'classical': 1,
        'puzzles': 1,
    }
    assert ChessRating.objects.get(user=bucky, pool='rapid').rating < 1176
    assert ChessRating.objects.get(user=bucky, pool='puzzles').rating == 1224


def test_draw_then_timeout_and_worker_retries(bucky, dmitry):
    white, black = player(bucky), player(dmitry)
    match = start(white, dmitry)
    for client, uci in [(white, 'g1f3'), (black, 'g8f6'), (white, 'f3g1'), (black, 'f6g8')] * 2:
        match = move(client, match, uci)
    assert ChessRatingEvent.objects.filter(result='draw', before=1200, after=1200).count() == 2
    assert match['ratings']['black']['delta'] == 0
    second = start(white, dmitry)
    ChessMatch.objects.filter(pk=second['id']).update(turn_started_at=timezone.now() - timedelta(hours=1))
    sweep_chess_matches()
    sweep_chess_matches()
    assert ChessRatingEvent.objects.count() == 4
    assert ChessRatingEvent.objects.get(user=bucky, match_id=second['id']).result == 'loss'
    assert ChessRating.objects.get(user=bucky).games == 2


def test_unfinished_challenges_practice_and_prelaunch_games_are_unrated(bucky, dmitry):
    host = player(bucky)
    challenge = create(host, dmitry).data
    assert act(host, challenge, 'cancel').data['ratings'] is None
    practice = create(host).data
    assert act(host, practice, 'resign').data['ratings'] is None
    match = start(host, dmitry)
    ChessMatch.objects.filter(pk=match['id']).update(status='finished', settled=True)
    assert host.get(f'{BASE}/{match["id"]}').data['ratings'] is None
    assert not ChessRating.objects.exists()
    assert not ChessRatingEvent.objects.exists()


def test_puzzle_first_result_is_final_and_provisional_k_ends_after_ten(bucky):
    first = rate_puzzle(bucky, 'one', 1200, False)
    retry = rate_puzzle(bucky, 'one', 1200, True)
    assert retry == first and retry.delta == -24
    rating = first.after
    for i in range(10):
        event = rate_puzzle(bucky, f'next-{i}', rating, True)
        assert event.delta == (24 if i < 9 else 12)
        rating = event.after
    assert ChessRating.objects.get(user=bucky).games == 11


@pytest.mark.django_db(transaction=True)
def test_simultaneous_first_games_with_reversed_hosts_keep_both_results(bucky, dmitry):
    first = start(player(bucky), dmitry)
    second = start(player(dmitry), bucky)
    barrier = Barrier(2)

    def resign(user, match):
        try:
            barrier.wait(timeout=5)
            return act(player(user), match, 'resign').status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        a = executor.submit(resign, bucky, first)
        b = executor.submit(resign, dmitry, second)
        assert a.result(timeout=15) == b.result(timeout=15) == 200

    for user in [bucky, dmitry]:
        earlier, later = ChessRatingEvent.objects.filter(user=user).order_by('id')
        current = ChessRating.objects.get(user=user)
        assert earlier.before == 1200 and later.before == earlier.after
        assert current.rating == later.after and current.games == 2
