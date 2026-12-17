"""Open membership and election upgrades through the live gameplay API."""

from copy import deepcopy
from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.apps import apps
from django.db import connection, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from freezegun import freeze_time
from model_bakery import baker

from thenewboston.tribes import services
from thenewboston.tribes.models import Tournament

from .test_integrity import action, client_for, snapshot
from .test_tournaments import another_tournament

pytestmark = pytest.mark.django_db(transaction=True)


def upgrade():
    migration = import_module('thenewboston.tribes.migrations.0019_open_citizenship')
    with transaction.atomic():
        migration.open_tournaments(apps, SimpleNamespace(connection=connection))


def test_join_before_kickoff_vote_switch_and_vote_again(tribes_game):
    game = tribes_game
    tournament = another_tournament(game)
    usa, india = (country['id'] for country in tournament.state['tribes'])
    guest = baker.make('users.User', is_active=True)
    client = client_for(guest)
    action(client_for(), tournament, 'join_country', tribe_id=usa, expected=401)
    action(client, tournament, 'join_country', tribe_id=999, expected=404)
    assert not tournament.participants.filter(user=guest).exists()
    request_id = uuid4()
    for _ in range(2):
        state = action(client, tournament, 'join_country', tribe_id=usa, request_id=request_id)
        assert state['viewer']['tribe_id'] == usa
        assert state['viewer']['has_asset_access']
        assert state['tournament']['max_players'] is None
        assert state['tournament']['player_count'] == 3
    action(client, tournament, 'vote', candidate_id=guest.pk)
    action(client, tournament, 'join_country', tribe_id=india)
    action(client, tournament, 'vote', candidate_id=game['bob_wallet'].owner_id)
    with freeze_time(tournament.starts_at):
        us, other = snapshot(client, tournament)['tribes']
        assert [us['shelter'], other['shelter']] == [1, 2]
        assert us['elections'][0]['votes'] == {}
        assert other['elections'][0]['votes'] == {str(guest.pk): game['bob_wallet'].owner_id}
        assert len(other['elections']) == 2
        assert other['leader_id'] == game['bob_wallet'].owner_id
        assert parse_datetime(other['elections'][1]['opens_at']) == tournament.starts_at
        assert other['elections'][1]['open_citizenship']
        newcomer = baker.make('users.User', is_active=True)
        second = client_for(newcomer)
        action(second, tournament, 'join_country', tribe_id=india)
        own = action(second, tournament, 'vote', candidate_id=newcomer.pk)['tribes'][1]
        assert own['elections'][1]['my_vote'] == newcomer.pk
        assert 'votes' not in own['elections'][1]
    with freeze_time(tournament.starts_at + timedelta(days=1)):
        results = snapshot(second, tournament)
        assert results['tribes'][1]['leader_id'] == newcomer.pk
        assert results['viewer']['has_asset_access']
        assert len(results['tribes'][1]['elections']) == 2
    with freeze_time(tournament.ends_at):
        action(second, tournament, 'join_country', tribe_id=usa, expected=400)


def test_rollout_reopens_voting_once_preserving_play_and_old_results(active_game):
    game = active_game
    tournament = game['tournament']
    action(game['alice'], tournament, 'treasury_deposit', amount=95)
    tournament.refresh_from_db()
    tournament.max_players = 2
    tournament.balance_settings = {'election_seconds': 120}
    tournament.save()
    original = deepcopy(tournament.state)
    guest = baker.make('users.User', is_active=True)
    client = client_for(guest)
    now = timezone.now()
    with freeze_time(now):
        upgrade()
        upgrade()
        tournament.refresh_from_db()
        assert tournament.max_players is None
        migrated = deepcopy(tournament.state)
        for country in migrated['tribes']:
            opened = country['elections'].pop()
            assert opened['id'] == 2
            assert parse_datetime(opened['opens_at']) == now
            assert parse_datetime(opened['closes_at']) == now + timedelta(seconds=120)
            assert not opened['closed']
        assert migrated == original
        joined = action(client, tournament, 'join_country', tribe_id=game['alice_tribe'])
        assert joined['tournament']['player_count'] == 3
        country = joined['tribes'][0]
        assert country['leader_id'] == game['alice_wallet'].owner_id
        assert country['treasury'] == 95
        assert not joined['viewer']['has_asset_access']
        action(client, tournament, 'vote', candidate_id=guest.pk)
    with freeze_time(now + timedelta(seconds=120)):
        state = snapshot(client, tournament)
        assert state['viewer']['has_asset_access']
        assert state['tribes'][0]['leader_id'] == guest.pk
        assert state['tribes'][1]['elections'][1]['outcome'] == 'incumbent'
        assert state['tribes'][1]['leader_id'] == game['bob_wallet'].owner_id
        upgrade()
        assert all(len(t['elections']) == 2 for t in snapshot(client, tournament)['tribes'])


def test_rollout_preserves_finished_retired_and_scheduled_elections(active_game):
    now = timezone.now()
    ends_at = now + timedelta(minutes=2)
    upcoming = another_tournament(active_game)
    Tournament.objects.filter(pk=upcoming.pk).update(max_players=2)
    active = active_game['tournament']
    active.ends_at = ends_at
    scheduled = active.state['tribes'][0]
    scheduled['elections'].append(
        {
            'id': 2,
            'opens_at': now.isoformat(),
            'closes_at': ends_at.isoformat(),
            'votes': {str(scheduled['leader_id']): scheduled['leader_id']},
            'closed': False,
            'winner_id': None,
        }
    )
    active.save()
    for status in ('finished', 'active'):
        Tournament.objects.create(
            title='Archived',
            status=status,
            starts_at=active.starts_at,
            ends_at=ends_at,
            max_players=2,
            gameplay_retired_at=now if status == 'active' else None,
            state=active.state,
        )
    with freeze_time(now):
        upgrade()
    upcoming.refresh_from_db()
    assert upcoming.max_players is None
    assert len(upcoming.state['tribes'][0]['elections']) == 1
    for archived in Tournament.objects.filter(title='Archived'):
        assert archived.max_players == 2
        assert archived.state == active.state
    active.refresh_from_db()
    assert active.state['tribes'][0] == scheduled
    assert parse_datetime(active.state['tribes'][1]['elections'][-1]['closes_at']) == ends_at


def test_legacy_application_is_cancelled_without_charges_or_forced_moves(active_game):
    game = active_game
    tournament = game['tournament']
    guest = baker.make('users.User', is_active=True)
    tournament.state['applications'].append(
        {
            'id': 500,
            'status': 'pending',
            'kind': 'application',
            'payer': 'tribe',
            'tribe_id': game['alice_tribe'],
            'user_id': guest.pk,
            'username': guest.username,
            'inviter_id': None,
            'max_fee': 20,
        }
    )
    tournament.save()
    client = client_for(guest)
    state = snapshot(client, tournament)
    assert state['applications'][-1]['status'] == 'cancelled'
    assert not state['viewer']['is_participant']
    action(game['alice'], tournament, 'approve_join', application_id=500, expected=400)
    action(client, tournament, 'join_country', tribe_id=game['bob_tribe'])
    assert not tournament.money_entries.exists()


def test_only_the_leader_can_grant_shared_asset_access_and_it_does_not_travel(active_game):
    game = active_game
    tournament = game['tournament']
    guest = baker.make('users.User', is_active=True)
    client = client_for(guest)
    action(game['alice'], tournament, 'treasury_deposit', amount=100)
    board = action(
        game['alice'],
        tournament,
        'post_contract',
        account='tribe',
        lines=[{'item': 'lumber', 'quantity': 10, 'reward': 5}],
    )
    market = action(
        game['alice'], tournament, 'create_listing', account='tribe', kind='buy', item='timber', quantity=5, price=1
    )
    listing = next(row for row in market['listings'] if row['kind'] == 'buy')
    action(client, tournament, 'join_country', tribe_id=game['alice_tribe'])
    action(client, tournament, 'message', text='I joined.')
    preview = services.check_transfer(
        guest,
        {'tournament_id': tournament.pk, 'source': 'tribe', 'destination': 'personal', 'item': 'bread', 'quantity': 1},
    )
    assert not preview['ok'] and 'elected leader' in preview['detail']
    for command, data in (
        ('grant_asset_access', {'user_id': guest.pk}),
        ('treasury_withdraw', {'amount': 5}),
        ('treasury_deposit', {'amount': 5}),
        ('queue_job', {'kind': 'craft', 'item': 'lumber'}),
        ('transfer_items', {'source': 'tribe', 'destination': 'personal', 'item': 'bread', 'quantity': 1}),
        ('upgrade_pack', {'source': 'tribe'}),
        ('create_listing', {'kind': 'sell', 'account': 'tribe'}),
        ('cancel_listing', {'listing_id': listing['id'], 'account': 'personal'}),
        ('fill_listings', {'account': 'tribe'}),
        ('post_contract', {'account': 'tribe'}),
        ('deliver_contract', {'account': 'tribe'}),
        ('cancel_contract', {'contract_id': board['contracts'][0]['id'], 'account': 'personal'}),
        ('purchase_land', {}),
        ('speed_up', {}),
    ):
        action(client, tournament, command, expected=403, **data)
    action(game['bob'], tournament, 'grant_asset_access', user_id=guest.pk, expected=404)
    allowed = action(game['alice'], tournament, 'grant_asset_access', user_id=guest.pk)
    assert allowed['tribes'][0]['members'][-1]['has_asset_access']
    state = action(client, tournament, 'treasury_withdraw', amount=5)
    assert state['viewer']['wallet_balance'] == 5
    moved = action(client, tournament, 'join_country', tribe_id=game['bob_tribe'])
    assert not moved['viewer']['has_asset_access']
    action(client, tournament, 'treasury_withdraw', amount=1, expected=403)


def test_personal_trades_work_but_newcomers_do_not_share_in_treasury_settlement(active_game):
    game = active_game
    tournament = game['tournament']
    guest = baker.make('users.User', is_active=True)
    client = client_for(guest)
    baker.make('wallets.Wallet', owner=guest, currency=game['alice_wallet'].currency, balance=50)
    action(game['alice'], tournament, 'treasury_deposit', amount=100)
    state = action(client, tournament, 'join_country', tribe_id=game['alice_tribe'])
    with freeze_time(tournament.starts_at + timedelta(hours=8)):
        later = snapshot(client, tournament)
        assert later['tribes'][0]['food'] == state['tribes'][0]['food'] - 1
    listing = next(row for row in state['listings'] if row['item'] == 'timber')
    bought = action(client, tournament, 'fill_listing', listing_id=listing['id'], quantity=1, account='personal')
    assert bought['viewer']['inventory']['timber'] == 1
    with freeze_time(tournament.ends_at):
        assert snapshot(client, tournament)['viewer']['wallet_balance'] == 50 - listing['price']
        assert snapshot(game['alice'], tournament)['viewer']['wallet_balance'] == 1000
