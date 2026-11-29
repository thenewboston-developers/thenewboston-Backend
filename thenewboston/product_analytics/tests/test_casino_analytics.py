from datetime import timedelta
from importlib import import_module
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import DatabaseError, transaction
from django.utils import timezone
from rest_framework.test import APIClient

from thenewboston.blackjack import engine as blackjack_engine
from thenewboston.casino.models import CasinoBet, CasinoGameConfig
from thenewboston.casino.services import create_commitment, move_funds, place_bet, reconcile_fund, settle_bet
from thenewboston.let_it_ride import engine as ride_engine
from thenewboston.product_analytics.models import AnalyticsEvent
from thenewboston.video_poker import engine as poker_engine
from thenewboston.wallets.models import Wallet

from .test_game_context import actor_request

pytestmark = pytest.mark.django_db
GAMES = ('slots', 'roulette', 'plinko', 'blackjack', 'video_poker', 'let_it_ride')
INTERACTIVE_GAMES = ('blackjack', 'video_poker', 'let_it_ride')


@pytest.fixture(autouse=True)
def configured_casino(settings, bucky_tnb_wallet, monkeypatch):
    settings.POSTHOG_ENABLED = True
    monkeypatch.setattr(Wallet, 'stream', lambda self: None)
    owner = bucky_tnb_wallet.owner
    owner.is_staff = True
    owner.save(update_fields=['is_staff'])
    Wallet.objects.filter(pk=bucky_tnb_wallet.pk).update(balance=200000)
    for game in GAMES:
        CasinoGameConfig.objects.update_or_create(
            game=game, defaults={'enabled': True, 'rules_version': 2 if game == 'slots' else 1, 'min_bet': 1}
        )
    move_funds(user=owner, amount=100000, request_id=uuid4(), kind='deposit')
    monkeypatch.setattr(blackjack_engine, 'shuffled_deck', lambda random: ['5C', '10H', '6S', '7D', '10C', '2D'])
    monkeypatch.setattr(
        poker_engine, 'shuffled_deck', lambda random: ['KS', 'KH', '4D', '7C', 'KD', '2S', '2H', '9C', '5D', '8H']
    )
    monkeypatch.setattr(ride_engine, 'deal', lambda random: (['TC', 'TD', '2H'], ['3S', 'TH']))


@pytest.fixture
def client(dmitry_tnb_wallet):
    client = APIClient()
    client.force_authenticate(dmitry_tnb_wallet.owner)
    client.credentials(HTTP_X_POSTHOG_DISTINCT_ID=str(uuid4()), HTTP_X_POSTHOG_SESSION_ID=str(uuid4()))
    return client


def wager(client, game):
    commitment = client.post('/api/casino/commitments', {}, format='json')
    assert commitment.status_code == 201
    return {
        'request_id': str(uuid4()),
        'commitment_id': commitment.data['id'],
        'client_seed': 'private-client-seed',
        'game': game,
        'amount': {'blackjack': 2, 'let_it_ride': 3}.get(game, 1),
        'selection': {'type': 'red'} if game == 'roulette' else {},
        'rules_version': 2 if game == 'slots' else 1,
    }


def start(client, game):
    payload = wager(client, game)
    response = client.post('/api/casino/bets', payload, format='json')
    assert response.status_code == 201, response.data
    return response.data, payload


def finish(client, receipt):
    actions = {'blackjack': ['stand'], 'video_poker': ['draw:11001'], 'let_it_ride': ['ride', 'pull']}
    for revision, action in enumerate(actions.get(receipt['game'], [])):
        payload = {'action_id': str(uuid4()), 'action': action, 'expected_revision': revision}
        path = f'/api/casino/bets/{receipt["request_id"]}/actions'
        response = client.post(path, payload, format='json')
        assert response.status_code == 200, response.data
        # A client retry returns the original action and cannot become another analytics event.
        assert client.post(path, payload, format='json').status_code == 200


def expire(receipt):
    CasinoBet.objects.filter(pk=receipt['id']).update(created_date=timezone.now() - timedelta(days=1))
    return import_module(f'thenewboston.{receipt["game"]}.services').expire_hand(bet_id=receipt['id'])


@pytest.mark.parametrize('game', GAMES)
def test_each_game_records_authoritative_rounds_once_without_financial_material(game, client, dmitry):
    receipt, payload = start(client, game)
    assert client.post('/api/casino/bets', payload, format='json').status_code == 201
    finish(client, receipt)
    assert client.get('/api/casino/bets').status_code == 200
    assert client.get(f'/api/casino/bets/{receipt["request_id"]}').status_code == 200
    started = AnalyticsEvent.objects.get(event='casino_round_started')
    completed = AnalyticsEvent.objects.get(event='casino_round_completed')
    assert started.occurred_at <= completed.occurred_at
    assert (
        started.properties['$session_id']
        == completed.properties['$session_id']
        == client._credentials['HTTP_X_POSTHOG_SESSION_ID']
    )
    for event in AnalyticsEvent.objects.all():
        assert event.distinct_id == str(dmitry.pk)
        assert event.properties['game'] == game
        assert event.properties['game_category'] == 'casino'
        assert event.properties['bet_id'] == receipt['id']
        assert event.properties['activity_type'] == 'player'
        assert not event.properties['internal_traffic']
        assert set(event.properties) <= {
            'game',
            'game_category',
            'bet_id',
            'activity_type',
            'outcome',
            'settlement_reason',
            'action',
            'analytics_version',
            'event_source',
            'internal_traffic',
            'auth_state',
            '$session_id',
            'user_id',
            'profile_url',
            '$set',
        }
        assert 'private-client-seed' not in str(event.properties)
        assert 'draw:11001' not in str(event.properties)
        assert receipt['fairness']['server_seed_hash'] not in str(event.properties)
    bet = CasinoBet.objects.get(pk=receipt['id'])
    expected_outcome = 'push' if bet.payout == bet.total_stake else ('win' if bet.payout > bet.total_stake else 'loss')
    assert completed.properties['outcome'] == expected_outcome
    assert completed.properties['settlement_reason'] == 'completed'
    expected_actions = {'blackjack': ['stand'], 'video_poker': ['draw'], 'let_it_ride': ['ride', 'pull']}.get(game, [])
    assert (
        list(
            AnalyticsEvent.objects.filter(event='casino_action_completed')
            .order_by('occurred_at')
            .values_list('properties__action', flat=True)
        )
        == expected_actions
    )
    assert reconcile_fund()['open_bets'] == 0


@pytest.mark.parametrize('game', GAMES)
@pytest.mark.parametrize('privacy_header', ['HTTP_X_POSTHOG_OPT_OUT', 'HTTP_DNT'])
def test_opt_out_allows_gameplay_without_tracking(game, privacy_header, client):
    client.credentials(**{**client._credentials, privacy_header: '1'})
    receipt, _ = start(client, game)
    finish(client, receipt)
    assert not AnalyticsEvent.objects.exists()
    assert reconcile_fund()['open_bets'] == 0


@pytest.mark.parametrize('game', GAMES)
def test_rejected_wager_does_not_start_a_round(game, client):
    payload = wager(client, game)
    response = client.post('/api/casino/bets', {**payload, 'amount': 0}, format='json')
    assert response.status_code == 400
    assert not AnalyticsEvent.objects.exists()
    assert not CasinoBet.objects.exists()


@pytest.mark.parametrize('game', INTERACTIVE_GAMES)
def test_rejected_action_does_not_count_as_play(game, client):
    receipt, _ = start(client, game)
    response = client.post(
        f'/api/casino/bets/{receipt["request_id"]}/actions',
        {'action_id': str(uuid4()), 'action': 'private-invalid-action', 'expected_revision': 0},
        format='json',
    )
    assert response.status_code == 400
    assert list(AnalyticsEvent.objects.values_list('event', flat=True)) == ['casino_round_started']


@pytest.mark.parametrize('game', INTERACTIVE_GAMES)
def test_worker_completion_is_background_without_an_old_session_or_fake_action(game, client):
    receipt, _ = start(client, game)
    expire(receipt)
    expire(receipt)
    completed = AnalyticsEvent.objects.get(event='casino_round_completed')
    assert completed.properties['activity_type'] == 'background'
    assert completed.properties['settlement_reason'] == 'timeout'
    assert '$session_id' not in completed.properties
    assert not AnalyticsEvent.objects.filter(event='casino_action_completed').exists()


@pytest.mark.parametrize('game', INTERACTIVE_GAMES)
def test_overdue_request_settles_in_background_without_counting_its_unplayed_action(game, client):
    receipt, _ = start(client, game)
    CasinoBet.objects.filter(pk=receipt['id']).update(created_date=timezone.now() - timedelta(days=1))
    response = client.post(
        f'/api/casino/bets/{receipt["request_id"]}/actions',
        {
            'action_id': str(uuid4()),
            'action': {'blackjack': 'stand', 'video_poker': 'draw:11001', 'let_it_ride': 'ride'}[game],
            'expected_revision': 0,
        },
        format='json',
    )
    assert response.status_code == 200 and response.data['status'] == 'settled'
    completed = AnalyticsEvent.objects.get(event='casino_round_completed')
    assert completed.properties['activity_type'] == 'background'
    assert '$session_id' not in completed.properties
    assert not AnalyticsEvent.objects.filter(event='casino_action_completed').exists()


def test_blackjack_natural_records_start_then_completion_without_a_fake_action(client, monkeypatch):
    monkeypatch.setattr(blackjack_engine, 'shuffled_deck', lambda random: ['AS', '10H', 'KS', '7D', '10C', '2D'])
    receipt, _ = start(client, 'blackjack')
    assert receipt['status'] == 'settled'
    assert list(AnalyticsEvent.objects.order_by('occurred_at').values_list('event', flat=True)) == [
        'casino_round_started',
        'casino_round_completed',
    ]


@pytest.mark.parametrize('game', INTERACTIVE_GAMES)
def test_read_only_privacy_choice_suppresses_later_timeout(game, client):
    receipt, _ = start(client, game)
    client.credentials(**{**client._credentials, 'HTTP_X_POSTHOG_OPT_OUT': '1'})
    assert client.get(f'/api/casino/bets/{receipt["request_id"]}').status_code == 200
    expire(receipt)
    assert not AnalyticsEvent.objects.filter(event='casino_round_completed').exists()


@pytest.mark.parametrize('game', INTERACTIVE_GAMES)
def test_untracked_old_hand_does_not_fabricate_background_activity(game, client, settings):
    settings.POSTHOG_ENABLED = False
    receipt, _ = start(client, game)
    settings.POSTHOG_ENABLED = True
    expire(receipt)
    assert not AnalyticsEvent.objects.exists()


def test_instant_recovery_is_background_and_does_not_fabricate_a_start(client):
    with patch('thenewboston.casino.services._settle_locked'):
        receipt, _ = start(client, 'slots')
    settle_bet(bet_id=receipt['id'])
    settle_bet(bet_id=receipt['id'])
    completed = AnalyticsEvent.objects.get(event='casino_round_completed')
    assert completed.properties['activity_type'] == 'background'
    assert '$session_id' not in completed.properties
    assert AnalyticsEvent.objects.filter(event='casino_round_started').count() == 1


def test_later_player_settlement_uses_current_session_and_preserves_internal_flag(client, dmitry):
    client.credentials(**{**client._credentials, 'HTTP_X_POSTHOG_INTERNAL_TRAFFIC': '1'})
    with patch('thenewboston.casino.services._settle_locked'):
        receipt, _ = start(client, 'slots')
    current_session = str(uuid4())
    with actor_request(dmitry.pk, HTTP_X_POSTHOG_SESSION_ID=current_session):
        settle_bet(bet_id=receipt['id'])
    completed = AnalyticsEvent.objects.get(event='casino_round_completed')
    assert completed.properties['$session_id'] == current_session
    assert completed.properties['activity_type'] == 'player'
    assert completed.properties['internal_traffic'] is True
    assert AnalyticsEvent.objects.get(event='casino_round_started').properties['$session_id'] != current_session


@pytest.mark.parametrize('untracked', [False, True])
def test_player_settlement_honors_current_opt_out_and_does_not_create_missing_snapshot(
    client, dmitry, settings, untracked
):
    settings.POSTHOG_ENABLED = not untracked
    with patch('thenewboston.casino.services._settle_locked'):
        receipt, _ = start(client, 'slots')
    settings.POSTHOG_ENABLED = True
    with actor_request(
        dmitry.pk, HTTP_X_POSTHOG_SESSION_ID=str(uuid4()), HTTP_X_POSTHOG_OPT_OUT='0' if untracked else '1'
    ):
        settle_bet(bet_id=receipt['id'])
    assert not AnalyticsEvent.objects.filter(event='casino_round_completed').exists()


@pytest.mark.parametrize('game', GAMES)
def test_outbox_failure_does_not_change_gameplay_or_money(game, client):
    with patch.object(AnalyticsEvent.objects, 'get_or_create', side_effect=DatabaseError('outbox unavailable')):
        receipt, _ = start(client, game)
        finish(client, receipt)
    assert not AnalyticsEvent.objects.exists()
    assert reconcile_fund()['open_bets'] == 0


def test_rollback_discards_the_round_and_outbox(client):
    with pytest.raises(RuntimeError, match='rollback'), transaction.atomic():
        receipt, _ = start(client, 'slots')
        assert AnalyticsEvent.objects.count() == 2
        raise RuntimeError('rollback')
    assert not CasinoBet.objects.filter(pk=receipt['id']).exists()
    assert not AnalyticsEvent.objects.exists()
    assert reconcile_fund()['balance'] == 100000


def test_no_request_context_cannot_opt_a_member_in(dmitry_tnb_wallet):
    user = dmitry_tnb_wallet.owner
    commitment = create_commitment(user=user)
    place_bet(
        user=user,
        request_id=uuid4(),
        commitment_id=commitment.pk,
        client_seed='private',
        game='slots',
        amount=1,
        rules_version=2,
    )
    assert not AnalyticsEvent.objects.exists()
