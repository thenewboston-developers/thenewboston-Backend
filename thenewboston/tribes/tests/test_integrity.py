"""Independent checks for money conservation, privacy, and the weekly cutoff."""

from datetime import timedelta
from random import Random
from uuid import uuid4

import pytest
from django.utils import timezone
from model_bakery import baker
from rest_framework.test import APIClient

from thenewboston.tribes.models import ActionReceipt, TribesControl
from thenewboston.tribes.rules import LEGACY_RECIPES, resolve_battle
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


def test_battle_is_simultaneous_and_proportional_with_conserved_damage():
    tribes = [{'id': i, 'name': f'Tribe {i}'} for i in range(1, 4)]
    plots = [{'id': i, 'tribe_id': i, 'x': i, 'y': i} for i in range(1, 4)]
    units = [
        {'id': 1, 'tribe_id': 1, 'controller_id': 11, 'item': 'catapult', 'quantity': 1, 'plot_id': 1, 'target_id': 3},
        {'id': 2, 'tribe_id': 2, 'controller_id': 22, 'item': 'scorpion', 'quantity': 1, 'plot_id': 2, 'target_id': 3},
        {
            'id': 3,
            'tribe_id': 3,
            'controller_id': 33,
            'item': 'barricade',
            'quantity': 1,
            'plot_id': 3,
            'target_id': None,
        },
        {'id': 4, 'tribe_id': 3, 'controller_id': 33, 'item': 'trebuchet', 'quantity': 1, 'plot_id': 3, 'target_id': 1},
    ]
    result = resolve_battle(tribes, units, plots)
    rows = {row['tribe_id']: row for row in result['standings']}
    assert rows[3]['raw_incoming'] == 92
    assert rows[3]['blocked'] == 30
    assert rows[3]['incoming'] == 62
    assert rows[1]['outgoing'] == 54
    assert rows[2]['outgoing'] == 8
    assert rows[3]['outgoing'] == rows[1]['incoming'] == 200
    assert sum(row['score'] for row in rows.values()) == 0
    assert sum(row['incoming'] for row in rows.values()) == sum(row['outgoing'] for row in rows.values())


def test_battle_ignores_missing_self_and_out_of_range_targets_and_shares_ties():
    tribes = [{'id': i, 'name': f'Tribe {i}'} for i in range(1, 4)]
    plots = [{'id': i, 'tribe_id': i, 'x': i * 10, 'y': i * 10} for i in range(1, 4)]
    units = [
        {
            'id': i,
            'tribe_id': 1,
            'controller_id': 11,
            'item': 'scorpion',
            'quantity': 10,
            'plot_id': 1,
            'target_id': target,
        }
        for i, target in enumerate((None, 1, 2, 999), 1)
    ]
    result = resolve_battle(tribes, units, plots)
    assert result['attacks'] == []
    assert all(row['score'] == 0 and row['rank'] == 1 for row in result['standings'])


def test_battle_conserves_damage_across_varied_multi_tribe_worlds():
    random = Random(1409)
    tribes = [{'id': i, 'name': f'Tribe {i}'} for i in range(1, 9)]
    plots = [{'id': i, 'tribe_id': i, 'x': i % 4, 'y': i // 4} for i in range(1, 9)]
    for _ in range(25):
        units = []
        for unit_id in range(1, 65):
            tribe_id = random.randint(1, 8)
            units.append(
                {
                    'id': unit_id,
                    'tribe_id': tribe_id,
                    'controller_id': tribe_id,
                    'item': random.choice(['scorpion', 'catapult', 'trebuchet', 'barricade', 'stone_wall']),
                    'quantity': random.randint(1, 10),
                    'plot_id': tribe_id,
                    'target_id': random.randint(1, 8),
                }
            )
        result = resolve_battle(tribes, units, plots)
        rows = result['standings']
        assert sum(row['score'] for row in rows) == 0
        assert sum(row['outgoing'] for row in rows) == sum(row['incoming'] for row in rows)
        for row in rows:
            assert row['incoming'] >= 0
            assert row['incoming'] + row['blocked'] == row['raw_incoming']
            assert row['blocked'] <= row['defense']
        for attack in result['attacks']:
            assert 0 <= attack['effective_damage'] <= attack['raw_damage']
        reverse = resolve_battle(list(reversed(tribes)), list(reversed(units)), list(reversed(plots)))
        assert [(row['tribe_id'], row['score']) for row in reverse['standings']] == [
            (row['tribe_id'], row['score']) for row in rows
        ]
