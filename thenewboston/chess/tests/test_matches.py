"""Chess HTTP contract, transactional settlement and worker retries."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from importlib import import_module
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.db import connections
from django.utils import timezone
from rest_framework.test import APIClient

from thenewboston.chess.models import ChessMatch
from thenewboston.chess.rules import initial_position
from thenewboston.chess.services import run_computer
from thenewboston.chess.tasks import sweep_chess_matches
from thenewboston.game_rewards.models import GameFund, GameRewardDecision
from thenewboston.game_rewards.services import contribute
from thenewboston.notifications.models import Notification
from thenewboston.wallets.models import Wallet

BASE = '/api/chess/matches'
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def computer_queue():
    with patch('thenewboston.chess.tasks.play_computer_turn.delay') as queue:
        yield queue


def player(user=None):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user)
    return client


def guest():
    client = APIClient()
    response = client.post('/api/guest-games/session', {}, format='json')
    assert response.status_code == 201
    client.credentials(HTTP_X_GUEST_TOKEN=response.data['token'])
    return client


def create(client, opponent=None, **options):
    payload = {'request_id': str(uuid4()), 'mode': 'computer', 'color': 'white', **options}
    if opponent:
        payload.update(mode='human', opponent_id=opponent.id)
    return client.post(BASE, payload, format='json')


def act(client, match, action, **params):
    return client.post(
        f'{BASE}/{match["id"]}/{action}', {'expected_version': match['version'], **params}, format='json'
    )


def move(client, match, uci):
    response = act(client, match, 'move', move=uci)
    assert response.status_code == 200, response.data
    return response.data


def start(host, opponent, **options):
    challenge = create(host, opponent, **options)
    assert challenge.status_code == 201, challenge.data
    response = act(player(opponent), challenge.data, 'accept')
    assert response.status_code == 200, response.data
    return response.data


def test_free_game_and_versioned_worker_retry(bucky, computer_queue):
    client = player(bucky)
    response = create(client, difficulty='normal', time_limit_seconds=300)
    assert response.status_code == 201
    match = response.data
    assert match['status'] == 'active'
    assert match['your_side'] == match['active_side'] == 'white'
    assert match['white']['username'] == 'bucky' and match['black'] is None
    assert match['board'] == initial_position()['board']
    assert len(match['legal_moves']) == 20 and 'e2e4' in match['legal_moves']
    assert not match['in_check'] and match['history'] == [] and match['moves'] == []
    assert match['clock_black_ms'] == match['clock_white_ms'] == 300000
    computer_queue.assert_not_called()

    first = move(client, match, 'e2e4')
    assert first['last_move'] == {'side': 'white', 'move': 'e2e4', 'san': 'e4'}
    assert first['active_side'] == 'black' and first['history'] == ['e4']
    computer_queue.assert_called_once_with(match['id'], first['version'])
    assert act(client, first, 'move', move='e7e5').status_code == 403
    run_computer(first['id'], first['version'])
    run_computer(first['id'], first['version'])
    latest = client.get(f'{BASE}/{match["id"]}').data
    assert latest['move_count'] == 2 and latest['active_side'] == 'white'
    assert latest['last_move']['move'] in first['legal_moves']
    assert latest['history'] == ['e4', latest['last_move']['san']]
    assert latest['moves'] == ['e2e4', latest['last_move']['move']]


def test_computer_starts_as_white_and_sweep_retries_an_outage(bucky, computer_queue):
    computer_queue.side_effect = OSError('broker unavailable')
    response = create(player(bucky), color='black')
    assert response.status_code == 201
    match = response.data
    assert match['active_side'] == 'white' and match['your_side'] == 'black'
    computer_queue.reset_mock(side_effect=True)
    sweep_chess_matches()
    computer_queue.assert_called_once_with(match['id'], match['version'])


@pytest.mark.parametrize(
    'options',
    [
        {'stake_amount': 1},
        {'mode': 'human'},
        {'color': 'green'},
        {'difficulty': 'invalid'},
        {'time_limit_seconds': 5},
        {'request_id': 'invalid'},
    ],
)
def test_reject_invalid_settings(bucky, options):
    assert create(player(bucky), **options).status_code == 400
    assert not ChessMatch.objects.exists()


def test_challenge_privacy_turn_ownership_and_stale_requests(bucky, dmitry):
    host, guest_player, spectator = player(bucky), player(dmitry), player()
    assert create(host, bucky).status_code == 400
    assert create(spectator).status_code == 401
    pending = create(host, dmitry).data
    assert pending['status'] == 'pending' and pending['legal_moves'] == []
    path = f'{BASE}/{pending["id"]}'
    assert spectator.get(path).status_code == 404
    assert spectator.get(BASE).data['count'] == 0
    assert act(host, pending, 'accept').status_code == 403
    assert act(guest_player, pending, 'cancel').status_code == 403
    assert act(host, pending, 'move', move='e2e4').status_code == 409
    match = act(guest_player, pending, 'accept').data
    assert match['your_side'] == 'black' and match['active_side'] == 'white'
    assert spectator.get(path).data['your_side'] is None
    listed = spectator.get(BASE, {'mine': 'exclude', 'status': 'active'}).data['results'][0]
    assert 'history' not in listed and 'legal_moves' not in listed and 'moves' not in listed
    assert act(spectator, match, 'move', move='e2e4').status_code == 401
    assert act(guest_player, match, 'move', move='e7e5').status_code == 403
    for illegal in ['e2e5', 'e7e5', 'e2e4q', 'a1a8', 'e1g1', 'a9b2', '', None, []]:
        assert act(host, match, 'move', move=illegal).status_code == 400
    assert host.get(path).data['version'] == match['version']
    moved = move(host, match, 'g1f3')
    assert act(host, match, 'move', move='e2e4').status_code == 409
    assert move(guest_player, moved, 'd7d5')['history'] == ['Nf3', 'd5']


@pytest.mark.parametrize('ending', ['cancel', 'decline', 'expire'])
def test_invitation_idempotency_and_refund(ending, bucky, dmitry, bucky_tnb_wallet):
    host = player(bucky)
    options = {'stake_amount': 100, 'request_id': str(uuid4())}
    match = create(host, dmitry, **options).data
    assert create(host, dmitry, **options).data['id'] == match['id']
    assert create(host, dmitry, **options, color='black').status_code == 409
    notification = Notification.objects.get(owner=dmitry)
    assert notification.payload['notification_type'] == 'CHESS_CHALLENGE'
    assert notification.payload['match_id'] == match['id']
    bucky_tnb_wallet.refresh_from_db()
    assert bucky_tnb_wallet.balance == 900
    if ending == 'expire':
        ChessMatch.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        sweep_chess_matches()
    else:
        assert act(host if ending == 'cancel' else player(dmitry), match, ending).status_code == 200
    assert act(player(dmitry), match, 'accept').status_code == 409
    assert ChessMatch.objects.get().ledger_entries.filter(action='refund').count() == 1
    bucky_tnb_wallet.refresh_from_db()
    assert bucky_tnb_wallet.balance == 1000


def test_insufficient_funds_are_atomic(bucky, dmitry, bucky_tnb_wallet, dmitry_tnb_wallet):
    host = player(bucky)
    assert create(host, dmitry, stake_amount=1001).status_code == 400
    assert not ChessMatch.objects.exists()
    match = create(host, dmitry, stake_amount=100).data
    dmitry_tnb_wallet.balance = 99
    dmitry_tnb_wallet.save()
    assert act(player(dmitry), match, 'accept').status_code == 400
    db_match = ChessMatch.objects.get()
    assert db_match.status == 'pending' and db_match.ledger_entries.count() == 1


def test_checkmate_pays_once_and_rematch_trades_colors(bucky, dmitry, bucky_tnb_wallet, dmitry_tnb_wallet):
    white, black = player(bucky), player(dmitry)
    match = start(white, dmitry, stake_amount=100, time_limit_seconds=600)
    for client, uci in [(white, 'f2f3'), (black, 'e7e5'), (white, 'g2g4'), (black, 'd8h4')]:
        match = move(client, match, uci)
    assert (match['status'], match['winner'], match['result_reason']) == ('finished', 'black', 'checkmate')
    assert match['in_check'] and match['history'] == ['f3', 'e5', 'g4', 'Qh4#']
    assert match['active_side'] is None and match['legal_moves'] == []
    assert act(white, match, 'resign').status_code == 409
    assert ChessMatch.objects.get().ledger_entries.get(action='payout').amount == 200
    bucky_tnb_wallet.refresh_from_db()
    dmitry_tnb_wallet.refresh_from_db()
    assert (bucky_tnb_wallet.balance, dmitry_tnb_wallet.balance) == (900, 1100)
    rematch = act(black, match, 'rematch').data
    assert rematch['your_side'] == 'white' and rematch['rematch_of'] == match['id']
    assert rematch['stake_amount'] == 100 and rematch['time_limit_seconds'] == 600
    assert act(white, match, 'rematch').data['id'] == rematch['id']


def test_move_and_resignation_freeze_only_the_running_clock(bucky, dmitry):
    white = player(bucky)
    match = start(white, dmitry, time_limit_seconds=300)
    ChessMatch.objects.update(turn_started_at=timezone.now() - timedelta(seconds=25))
    moved = move(white, match, 'e2e4')
    assert 274000 <= moved['clock_white_ms'] <= 275000
    assert moved['clock_black_ms'] == 300000
    ChessMatch.objects.update(turn_started_at=timezone.now() - timedelta(seconds=10))
    result = act(white, moved, 'resign').data
    assert result['winner'] == 'black'
    assert result['clock_white_ms'] == moved['clock_white_ms']
    assert 289000 <= result['clock_black_ms'] <= 290000


def test_repetition_returns_both_stakes(bucky, dmitry, bucky_tnb_wallet, dmitry_tnb_wallet):
    white, black = player(bucky), player(dmitry)
    match = start(white, dmitry, stake_amount=100)
    for client, uci in [(white, 'g1f3'), (black, 'g8f6'), (white, 'f3g1'), (black, 'f6g8')] * 2:
        match = move(client, match, uci)
    assert match['status'] == 'finished' and match['winner'] is None
    assert match['result_reason'] == 'threefold_repetition'
    assert ChessMatch.objects.get().ledger_entries.filter(action='refund').count() == 2
    bucky_tnb_wallet.refresh_from_db()
    dmitry_tnb_wallet.refresh_from_db()
    assert bucky_tnb_wallet.balance == dmitry_tnb_wallet.balance == 1000


def test_underpromotion_requires_an_explicit_piece_and_can_draw(bucky, dmitry):
    white = player(bucky)
    match = start(white, dmitry)
    position = {
        **initial_position(),
        'castling': '',
        'board': ['.......k', 'P.......'] + ['........'] * 5 + ['.......K'],
    }
    ChessMatch.objects.update(position=position)
    assert act(white, match, 'move', move='a7a8').status_code == 400
    result = move(white, match, 'a7a8n')
    assert result['board'][0] == 'N......k' and result['history'] == ['a8=N'] and result['moves'] == ['a7a8n']
    assert result['result_reason'] == 'insufficient_material' and result['winner'] is None


@pytest.mark.parametrize('bare_king', [False, True])
def test_fallen_clock_on_read_and_no_reward_for_a_worker_timeout(bucky, bare_king):
    client = player(bucky)
    match = create(client, color='black').data
    row = '.......k' if bare_king else 'r......k'
    position = {**initial_position(), 'castling': '', 'board': [row] + ['........'] * 6 + ['R......K']}
    ChessMatch.objects.update(
        position=position, turn_started_at=timezone.now() - timedelta(seconds=2), clock_white_ms=1000
    )
    result = client.get(f'{BASE}/{match["id"]}').data
    assert result['clock_white_ms'] == 0 and result['result_reason'] == 'timeout'
    assert result['winner'] == (None if bare_king else 'black')
    assert result['computer_reward']['status'] == 'not_eligible'
    run_computer(match['id'], match['version'])
    assert ChessMatch.objects.get().move_count == 0


@pytest.mark.parametrize('as_guest', [True, False])
def test_checkmate_over_computer_only_pays_members_once(as_guest, bucky, bucky_tnb_wallet, dmitry_tnb_wallet):
    contribute(user=dmitry_tnb_wallet.owner, amount=250, request_id=uuid4())
    cache.clear()
    client = guest() if as_guest else player(bucky)
    match = create(client).data
    with patch('thenewboston.chess.ai.choose_move', side_effect=['e7e5', 'b8c6', 'g8f6']):
        for uci in ['e2e4', 'f1c4', 'd1h5']:
            match = move(client, match, uci)
            run_computer(match['id'], match['version'])
            match = client.get(f'{BASE}/{match["id"]}').data
    result = move(client, match, 'h5f7')
    assert result['winner'] == 'white' and result['result_reason'] == 'checkmate'
    assert result['computer_reward'] == {'status': 'guest' if as_guest else 'paid', 'amount': 100, 'currency': 'TNB'}
    assert act(client, match, 'move', move='h5f7').status_code == 409
    assert GameRewardDecision.objects.filter(game='chess').count() == (0 if as_guest else 1)
    bucky_tnb_wallet.refresh_from_db()
    assert bucky_tnb_wallet.balance == (1000 if as_guest else 1100)
    assert GameFund.objects.get().balance == (250 if as_guest else 150)


def test_guest_is_private_and_free_only(bucky):
    cache.clear()
    client = guest()
    assert create(client, stake_amount=1).status_code == 400
    assert create(client, bucky).status_code == 400
    response = create(client)
    match = response.data
    assert response['Cache-Control'] == 'private, no-store'
    assert match['guest_mode'] and match['your_side'] == 'white'
    for stranger in (player(), player(bucky), guest()):
        assert stranger.get(f'{BASE}/{match["id"]}').status_code == 404
        assert stranger.get(BASE).data['count'] == 0
    assert act(guest(), match, 'resign').status_code == 404
    result = act(client, match, 'resign').data
    assert result['winner'] == 'black' and result['result_reason'] == 'resignation'
    rematch = act(client, result, 'rematch').data
    assert rematch['guest_session_id'] == match['guest_session_id'] and rematch['id'] != match['id']


@pytest.mark.django_db(transaction=True)
def test_concurrent_mate_and_resignation_cannot_double_pay(
    bucky, dmitry, bucky_tnb_wallet, dmitry_tnb_wallet, monkeypatch
):
    monkeypatch.setattr(Wallet, 'stream', lambda self: None)
    white, black = player(bucky), player(dmitry)
    match = start(white, dmitry, stake_amount=100)
    for client, uci in [(white, 'f2f3'), (black, 'e7e5'), (white, 'g2g4')]:
        match = move(client, match, uci)

    barrier = Barrier(2)

    def finish(client, action, **kwargs):
        try:
            barrier.wait(timeout=5)
            return act(client, match, action, **kwargs).status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        mate = executor.submit(finish, black, 'move', move='d8h4')
        resign = executor.submit(finish, white, 'resign')
        assert sorted([mate.result(timeout=15), resign.result(timeout=15)]) == [200, 409]
    db_match = ChessMatch.objects.get()
    assert db_match.settled and db_match.winner == 'black'
    assert db_match.ledger_entries.get(action='payout').amount == 200
    dmitry_tnb_wallet.refresh_from_db()
    assert dmitry_tnb_wallet.balance == 1100


def test_migration_restores_coordinates_for_matches_played_before_they_were_stored(bucky, dmitry):
    from django.apps import apps

    white = player(bucky)
    match = start(white, dmitry)
    match = move(white, match, 'e2e4')
    move(player(dmitry), match, 'e7e5')
    unplayed = start(white, dmitry)
    ChessMatch.objects.update(moves=[])

    import_module('thenewboston.chess.migrations.0002_chessmatch_moves').record_moves(apps, None)

    assert ChessMatch.objects.get(pk=match['id']).moves == ['e2e4', 'e7e5']
    assert ChessMatch.objects.get(pk=unplayed['id']).moves == []
