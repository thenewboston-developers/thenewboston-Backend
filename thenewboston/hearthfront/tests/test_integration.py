"""The migrated game uses the site's identity, database, and timer infrastructure."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from threading import Barrier
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import close_old_connections, connection
from django.test import Client, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from thenewboston.currencies.models import Currency
from thenewboston.hearthfront import catalog, services
from thenewboston.hearthfront.models import Account, Card, GameTransfer, Match, Player, PlayerCrest, WalletEvent
from thenewboston.hearthfront.tasks import sweep_hearthfront
from thenewboston.hearthfront.tests.helpers import create_player, jwt_client
from thenewboston.wallets.models import Wallet

pytestmark = pytest.mark.django_db


def test_existing_site_user_bootstraps_once_with_jwt_and_no_new_credentials():
    user = get_user_model().objects.create_user(username='ExistingSiteMember', password='Site!Password!42')
    original_password = user.password
    assert not Player.objects.filter(user=user).exists()
    client = jwt_client(user)
    first = client.get('/api/hearthfront/me')
    assert first.status_code == 200, first.content
    data = first.json()
    assert data['user']['username'] == user.username
    assert data['account']['balance'] == 0
    assert len(data['account']['account_number']) == 64
    assert data['unlocked_edition_ids'] == ['hearthlands']
    assert data['active_match_id'] is None
    assert data['fort_name'] == 'The last light keep'
    player = Player.objects.get(user=user)
    assert len(player.deck) == len(set(player.deck)) == 24
    assert Card.objects.filter(owner=player, starter=True).count() == 24
    assert set(player.cards.values_list('definition_id', flat=True)) == set(catalog.STARTER_IDS)
    assert PlayerCrest.objects.filter(player=player).count() == 1
    assert not WalletEvent.objects.filter(player=player).exists()
    assert client.get('/api/hearthfront/me').json()['account'] == data['account']
    assert Player.objects.count() == Account.objects.count() == 1
    assert Card.objects.count() == 24
    user.refresh_from_db()
    assert user.password == original_password
    assert all(value not in first.content.decode() for value in ('password', 'signing_key', 'private_key'))
    assert first['Cache-Control'] == 'private, no-store'
    assert 'Authorization' in first['Vary']


def test_game_rewards_and_purchases_do_not_create_or_update_site_currency_wallets():
    player = create_player('GameEconomyOnly')
    wallets = list(Wallet.objects.order_by('pk').values())
    currencies = list(Currency.objects.order_by('pk').values())
    services.grant_coins(player.user.username, 100)
    services.buy_pack(player)
    assert services.me(player)['account']['balance'] == 0
    assert list(Wallet.objects.order_by('pk').values()) == wallets
    assert list(Currency.objects.order_by('pk').values()) == currencies
    assert len(player.cards.all()) == 29


@pytest.mark.parametrize(
    'path', ['me', 'collection', 'deck', 'wallet', 'campaign', 'matches', 'matches/current', 'crafting']
)
def test_private_state_requires_authentication_and_never_provisions_guests(path):
    response = Client().get(f'/api/hearthfront/{path}')
    assert response.status_code == 401, response.content
    assert not Player.objects.exists()
    assert not Account.objects.exists()


@pytest.mark.parametrize('path', ['signup', 'login', 'logout'])
def test_game_does_not_create_a_parallel_authentication_system(path):
    response = Client().post(f'/api/hearthfront/{path}', {'username': 'AnotherIdentity', 'password': 'NoNewLogin!12'})
    assert response.status_code == 404
    assert not Player.objects.exists()
    assert not get_user_model().objects.filter(username='AnotherIdentity').exists()


def test_expired_invalid_and_inactive_site_tokens_are_rejected():
    user = get_user_model().objects.create_user(username='ExpiredSiteIdentity')
    token = AccessToken.for_user(user)
    token.set_exp(lifetime=-timedelta(minutes=1))
    client = APIClient()
    for value in (str(token), 'not-a-token'):
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {value}')
        assert client.get('/api/hearthfront/me').status_code == 401
    active_token = str(AccessToken.for_user(user))
    user.is_active = False
    user.save(update_fields=['is_active'])
    client.credentials(HTTP_AUTHORIZATION=f'Bearer {active_token}')
    assert client.get('/api/hearthfront/me').status_code == 401
    assert not Player.objects.exists()


def test_reused_client_switches_identity_without_exposing_other_collection_or_match():
    first, second = create_player('FirstSitePlayer'), create_player('SecondSitePlayer')
    services.grant_coins(first.user.username, 17)
    active = services.start_match(first)
    client = jwt_client(first.user)
    assert client.get('/api/hearthfront/me').json()['active_match_id'] == active['id']
    client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(second.user)}')
    data = client.get('/api/hearthfront/me').json()
    assert data['user']['username'] == second.user.username
    assert data['account']['balance'] == 0
    assert data['active_match_id'] is None
    assert data['account']['account_number'] != first.account_id
    collection = client.get('/api/hearthfront/collection').json()['cards']
    assert {card['id'] for card in collection} == set(second.deck)
    assert not set(first.deck) & {card['id'] for card in collection}
    assert client.get(f'/api/hearthfront/matches/{active["id"]}').status_code == 404
    assert client.post(f'/api/hearthfront/matches/{active["id"]}/concede', {}, format='json').status_code == 404
    client.credentials()
    assert client.get('/api/hearthfront/me').status_code == 401


def test_jwt_mutations_do_not_require_site_session_cookies():
    player = create_player('JwtWithoutCookies')
    client = jwt_client(player.user, enforce_csrf_checks=True)
    response = client.patch('/api/hearthfront/me', {'fort_name': 'One Site Identity'}, format='json')
    assert response.status_code == 200
    assert response.json()['fort_name'] == 'One Site Identity'
    assert 'sessionid' not in client.cookies


def test_staff_analysis_accepts_site_jwt_without_creating_game_account():
    user = get_user_model().objects.create_user(username='SiteAnalyst', is_staff=True)
    response = jwt_client(user).get('/api/hearthfront/internal/battles')
    assert response.status_code == 200
    assert response.json()['battles'] == []
    assert response['Cache-Control'] == 'private, no-store'
    assert not Player.objects.filter(user=user).exists()


@pytest.mark.django_db(transaction=True)
def test_parallel_first_visits_create_one_wallet_and_one_starter_deck():
    if connection.vendor != 'postgresql':
        pytest.skip('Requires PostgreSQL row locks.')
    user = get_user_model().objects.create_user(username='ConcurrentFirstVisit')
    barrier = Barrier(2)

    def visit():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return services.ensure_player(user).pk
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(lambda _: visit(), range(2)))
    assert ids[0] == ids[1]
    assert Player.objects.count() == Account.objects.count() == 1
    assert Card.objects.count() == 24
    assert PlayerCrest.objects.count() == 1
    assert not WalletEvent.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_worker_continues_wars_and_crafting_after_match_query_failure():
    error = ConnectionError('Simulated database outage')
    with (
        patch('thenewboston.hearthfront.tasks.Match.objects.filter', side_effect=error),
        patch('thenewboston.hearthfront.tasks.tick_wars') as wars,
        patch('thenewboston.hearthfront.tasks.tick_alliances') as crafting,
        patch('thenewboston.hearthfront.tasks.sentry_sdk.capture_exception') as capture,
    ):
        assert sweep_hearthfront() == 0
    wars.assert_called_once_with()
    crafting.assert_called_once_with()
    capture.assert_called_once_with(error)


@pytest.mark.django_db(transaction=True)
def test_worker_keeps_crafting_independent_of_war_failure():
    error = RuntimeError('Simulated war failure')
    with (
        patch('thenewboston.hearthfront.tasks.tick_wars', side_effect=error),
        patch('thenewboston.hearthfront.tasks.tick_alliances') as crafting,
        patch('thenewboston.hearthfront.tasks.sentry_sdk.capture_exception') as capture,
    ):
        sweep_hearthfront()
    crafting.assert_called_once_with()
    capture.assert_called_once_with(error)


def test_verify_command_reports_catalog_and_schedule_without_mutating_player_state():
    player = create_player('DeploymentCheck')
    started = services.start_match(player)
    match = Match.objects.get(pk=started['id'])
    original = match.state
    counts = [model.objects.count() for model in (Player, Account, Card, Match, WalletEvent, GameTransfer)]
    output = StringIO()
    call_command('verify_hearthfront', stdout=output)
    assert 'Hearthfront verified:' in output.getvalue()
    assert '"cards": 136' in output.getvalue()
    assert 'tasks.sweep_hearthfront' in output.getvalue()
    assert [model.objects.count() for model in (Player, Account, Card, Match, WalletEvent, GameTransfer)] == counts
    match.refresh_from_db()
    assert match.state == original


def test_verify_command_rejects_missing_timer_registration():
    with override_settings(CELERY_BEAT_SCHEDULE={}), pytest.raises(CommandError, match='not scheduled'):
        call_command('verify_hearthfront', stdout=StringIO())


@pytest.mark.parametrize('path', ['catalog', 'editions'])
def test_authenticated_public_catalog_is_never_shared_cached(path):
    player = create_player('CatalogViewer')
    response = jwt_client(player.user).get(f'/api/hearthfront/{path}')
    assert response.status_code == 200
    assert response['Cache-Control'] == 'private, no-store'
    assert 'Authorization' in response['Vary']
    guest = Client().get(f'/api/hearthfront/{path}')
    assert guest.status_code == 200


def test_absolute_media_conversion_preserves_literal_player_text():
    player = create_player('LiteralFortName')
    value = '/api/hearthfront/example'
    response = jwt_client(player.user).patch('/api/hearthfront/me', {'fort_name': value}, format='json')
    assert response.status_code == 200
    assert response.json()['fort_name'] == value
    public = Client().get(f'/api/hearthfront/profiles/{player.user.username}')
    assert public.status_code == 200
    assert public.json()['fort_name'] == value
