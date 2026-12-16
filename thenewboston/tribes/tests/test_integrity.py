"""Independent checks for money conservation, privacy, and standings."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from model_bakery import baker
from rest_framework.test import APIClient

from thenewboston.tribes.models import ActionReceipt, TribesControl
from thenewboston.tribes.rules import LEGACY_RECIPES
from thenewboston.tribes.services import add_participant, assign_participant, create_country, create_tournament
from thenewboston.wallets.models import Wallet

pytestmark = pytest.mark.django_db(transaction=True)


def client_for(user=None):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user)
    return client


def action(client, tournament, action_name, *, expected=200, request_id=None, **fields):
    response = client.post(
        '/api/tribes/actions',
        {'tournament_id': tournament.pk, 'request_id': str(request_id or uuid4()), 'action': action_name, **fields},
        format='json',
    )
    assert response.status_code == expected, response.data
    return response.data


def snapshot(client, tournament):
    response = client.get('/api/tribes/state', {'tournament_id': tournament.pk})
    assert response.status_code == 200, response.data
    return response.data


@pytest.fixture
def tribes_game(bucky_tnb_wallet, dmitry_tnb_wallet, monkeypatch):
    monkeypatch.setattr(Wallet, 'stream', lambda self: None)
    TribesControl.objects.update_or_create(
        pk=1, defaults={'writes_enabled': True, 'processing_enabled': True, 'transition_completed': True}
    )
    alice = client_for(bucky_tnb_wallet.owner)
    bob = client_for(dmitry_tnb_wallet.owner)
    admin = baker.make('users.User', is_staff=True, is_superuser=True)
    tournament = create_tournament(
        title='Test tournament', starts_at=timezone.now() + timedelta(days=1), max_players=12, actor=admin
    )
    add_participant(tournament.pk, bucky_tnb_wallet.owner_id, actor=admin)
    add_participant(tournament.pk, dmitry_tnb_wallet.owner_id, actor=admin)
    for code, wallet in [('US', bucky_tnb_wallet), ('IN', dmitry_tnb_wallet)]:
        tournament = create_country(tournament.pk, country_code=code, actor=admin)
        country = tournament.state['tribes'][-1]
        tournament = assign_participant(tournament.pk, wallet.owner_id, country['id'], actor=admin)
    # Communications tests isolate already-elected countries; elections themselves
    # are exercised through their real vote/close paths in test_membership.
    for country in tournament.state['tribes']:
        # Financial/membership invariants run with the old military recipes already learned.
        country['known_recipes'] = sorted(LEGACY_RECIPES)
        country['leader_id'] = country['members'][0]['id']
        country['elections'][0].update(
            closed=True,
            winner_id=country['leader_id'],
            outcome='no_votes',
            tied=[country['leader_id']],
            usernames={str(member['id']): member['username'] for member in country['members']},
            votes={},
        )
    tournament.save(update_fields=['state'])
    first = snapshot(alice, tournament)
    second = snapshot(bob, tournament)
    return {
        'admin': admin,
        'alice': alice,
        'alice_wallet': bucky_tnb_wallet,
        'alice_tribe': first['viewer']['tribe_id'],
        'bob': bob,
        'bob_wallet': dmitry_tnb_wallet,
        'bob_tribe': second['viewer']['tribe_id'],
        'tournament': tournament,
    }


@pytest.fixture
def active_game(tribes_game):
    tournament = tribes_game['tournament']
    tournament.starts_at = timezone.now() - timedelta(seconds=1)
    tournament.ends_at = tournament.starts_at + timedelta(days=7)
    tournament.save(update_fields=['starts_at', 'ends_at'])
    snapshot(tribes_game['alice'], tournament)
    tournament.refresh_from_db()
    assert tournament.status == 'active'
    return tribes_game


def test_actual_wallet_funding_is_idempotent_and_never_granted(active_game):
    game = active_game
    wallet = game['alice_wallet']
    assert snapshot(game['alice'], game['tournament'])['viewer']['wallet_balance'] == 1000
    request_id = uuid4()
    first = action(game['alice'], game['tournament'], 'treasury_deposit', amount=600, request_id=request_id)
    retry = action(game['alice'], game['tournament'], 'treasury_deposit', amount=600, request_id=request_id)
    assert first['viewer']['wallet_balance'] == retry['viewer']['wallet_balance'] == 400
    action(game['alice'], game['tournament'], 'treasury_deposit', amount=601, request_id=request_id, expected=409)
    wallet.refresh_from_db()
    assert wallet.balance == 400
    tribe = next(t for t in retry['tribes'] if t['id'] == game['alice_tribe'])
    assert tribe['treasury'] == 600
    assert ActionReceipt.objects.filter(actor=wallet.owner, request_id=request_id).count() == 1


def test_recruitment_cannot_take_treasury_funds_before_roster_locks(tribes_game):
    game = tribes_game
    action(game['alice'], game['tournament'], 'treasury_deposit', amount=100, expected=400)
    game['alice_wallet'].refresh_from_db()
    assert game['alice_wallet'].balance == 1000


@pytest.mark.parametrize('amount', [True, False, 0, -1, 1.5, '1', 10**20])
def test_treasury_rejects_invalid_amounts_without_mutation(active_game, amount):
    game = active_game
    action(game['alice'], game['tournament'], 'treasury_deposit', amount=amount, expected=400)
    game['alice_wallet'].refresh_from_db()
    assert game['alice_wallet'].balance == 1000


@pytest.mark.parametrize('item', [[], {}, None, True, 123])
def test_malformed_building_item_is_a_validation_error(active_game, item):
    game = active_game
    own_plot = next(
        p for p in snapshot(game['alice'], game['tournament'])['plots'] if p['tribe_id'] == game['alice_tribe']
    )
    action(
        game['alice'], game['tournament'], 'queue_job', kind='build', item=item, plot_id=own_plot['id'], expected=400
    )


def test_public_and_rival_views_never_expose_treasury_or_correspondence(active_game):
    game = active_game
    alice, bob, tournament = game['alice'], game['bob'], game['tournament']
    action(alice, tournament, 'treasury_deposit', amount=123)
    action(alice, tournament, 'message', to_tribe_id=game['alice_tribe'], text='Private military plan')
    action(bob, tournament, 'message', to_tribe_id=game['alice_tribe'], text='A diplomatic proposal')
    own = snapshot(alice, tournament)
    rival = snapshot(bob, tournament)
    stranger = snapshot(client_for(baker.make('users.User')), tournament)
    public = snapshot(client_for(), tournament)
    assert {'Private military plan', 'A diplomatic proposal'} <= {m['text'] for m in own['messages']}
    assert {m['text'] for m in rival['messages']} == {'A diplomatic proposal'}
    for state in (stranger, public):
        assert state['messages'] == []
        assert state['activity'] == []
    for state in (rival, stranger, public):
        tribe = next(t for t in state['tribes'] if t['id'] == game['alice_tribe'])
        assert tribe['treasury'] is None
        assert tribe['inventory'] is None


def test_finished_tournament_without_live_attacks_keeps_its_recorded_standings(active_game):
    game = active_game
    tournament = game['tournament']
    standings = [
        {'tribe_id': game['alice_tribe'], 'rank': 1, 'score': 15, 'outgoing': 15, 'incoming': 0},
        {'tribe_id': game['bob_tribe'], 'rank': 2, 'score': -15, 'outgoing': 0, 'incoming': 15},
    ]
    tournament.status = 'finished'
    del tournament.state['attacks']
    tournament.state['battle'] = {'standings': standings, 'attacks': []}
    tournament.save(update_fields=['state', 'status'])

    state = snapshot(game['alice'], tournament)
    assert state['attacks'] == []
    assert state['standings'] == state['battle']['standings'] == standings
