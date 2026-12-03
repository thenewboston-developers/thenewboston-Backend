"""Country inventory movements and private activity API."""

import pytest
from model_bakery import baker

from thenewboston.tribes.models import Activity

from .test_integrity import action, client_for, snapshot

pytestmark = pytest.mark.django_db(transaction=True)


def own_tribe(game, state):
    return next(t for t in state['tribes'] if t['id'] == game['alice_tribe'])


def give_goods(game, owner, **goods):
    tournament = game['tournament']
    tournament.refresh_from_db()
    tournament.state['players'][str(game[f'{owner}_wallet'].owner_id)]['inventory'].update(goods)
    tournament.save(update_fields=['state'])


def activity(game, owner='alice'):
    return list(
        Activity.objects.filter(tournament=game['tournament'], tribe_id=game[f'{owner}_tribe'])
        .order_by('id')
        .values_list('text', flat=True)
    )


def test_transfers_respect_pack_capacity_and_country_storage(active_game):
    game = active_game
    give_goods(game, 'alice', timber=20)
    state = action(
        game['alice'],
        game['tournament'],
        'transfer_items',
        item='timber',
        quantity=10,
        source='personal',
        destination='tribe',
    )
    assert own_tribe(game, state)['inventory']['timber'] == 10
    assert state['viewer']['inventory']['timber'] == 10
    state = action(
        game['alice'],
        game['tournament'],
        'transfer_items',
        item='timber',
        quantity=5,
        source='tribe',
        destination='tribe',
        recipient_tribe_id=game['bob_tribe'],
    )
    assert own_tribe(game, state)['inventory']['timber'] == 5
    assert any('timber' in entry for entry in activity(game, 'bob'))
    give_goods(game, 'alice', timber=100)
    action(
        game['alice'],
        game['tournament'],
        'transfer_items',
        item='timber',
        quantity=1,
        source='tribe',
        destination='personal',
        expected=400,
    )
    assert snapshot(game['alice'], game['tournament'])['viewer']['inventory']['timber'] == 100


def test_activity_is_country_private_and_paginated(active_game):
    game = active_game
    for index in range(110):
        Activity.objects.create(tournament=game['tournament'], tribe_id=game['alice_tribe'], text=f'Entry {index}')
    response = game['alice'].get('/api/tribes/activity', {'tournament_id': game['tournament'].pk})
    assert response.status_code == 200
    assert response.data['next_before']
    next_page = game['alice'].get(
        '/api/tribes/activity', {'tournament_id': game['tournament'].pk, 'before': response.data['next_before']}
    )
    assert next_page.status_code == 200
    assert not ({r['id'] for r in response.data['results']} & {r['id'] for r in next_page.data['results']})
    rival = game['bob'].get('/api/tribes/activity', {'tournament_id': game['tournament'].pk})
    assert not any(row['text'].startswith('Entry') for row in rival.data['results'])
    outsider = client_for(baker.make('users.User'))
    assert outsider.get('/api/tribes/activity', {'tournament_id': game['tournament'].pk}).status_code == 403


@pytest.mark.parametrize('action_name', ['transfer_unit', 'create_tribe', 'set_tribe_captain', 'transfer_tnb'])
def test_replaced_commands_are_removed(active_game, action_name):
    game = active_game
    action(game['alice'], game['tournament'], action_name, expected=400)
