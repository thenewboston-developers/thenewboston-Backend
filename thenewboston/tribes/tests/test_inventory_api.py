"""What players see before goods move: work reservations by item and the transfer check. Whose pack goods may enter."""

import pytest
from freezegun import freeze_time
from model_bakery import baker
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from thenewboston.tribes import services

from .test_country_economy import act, fresh, land, seed_goods

CHECK_URL = '/api/tribes/transfers/check'
OWN_PACK_ONLY = 'You can move goods into your own pack only, not into another player’s.'


def add_teammate(game, inventory=None):
    """A second US player carrying goods of their own."""
    user = baker.make('users.User', username='carol')
    tournament = fresh(game)
    tournament.state['tribes'][0]['members'].append({'id': user.pk, 'username': user.username})
    tournament.state['players'][str(user.pk)] = {
        'id': user.pk,
        'username': user.username,
        'inventory': dict(inventory or {}),
        'production': {},
    }
    tournament.save(update_fields=['state'])
    return user


def check(game, user=None, **data):
    return services.check_transfer(user or game['alice'], {'tournament_id': game['tournament'].pk, **data})


def leave_room(game, index, free):
    """Fill a country's warehouse with stone until only `free` spaces are left."""
    tournament = fresh(game)
    tribe = tournament.state['tribes'][index]
    room = services._room(tournament, tribe, None, 'tribe', 'timber')
    tribe['inventory']['stone'] = tribe['inventory'].get('stone', 0) + room - free
    tournament.save(update_fields=['state'])


def test_state_lists_work_reservations_by_item(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 40}, personal={'timber': 30})
    with freeze_time(game['start']):
        plot_id = land(game)['id']
        act(game, 'queue_job', kind='craft', item='lumber', quantity=5, plot_id=plot_id, source='personal')
        result = act(game, 'queue_job', kind='craft', item='lumber', quantity=8, plot_id=plot_id, source='tribe')
        viewer, us, india = result['viewer'], *result['tribes']
        assert viewer['reserved'] == {'timber': 10}
        assert viewer['inventory']['timber'] == 20
        assert viewer['storage']['used'] == sum(viewer['inventory'].values()) + 10
        assert us['reserved'] == {'timber': 16}
        assert us['inventory']['timber'] == 24
        assert india['reserved'] is None
        assert all('reserved' not in job for job in result['jobs'])

        result = act(game, 'cancel_job', job_id=result['jobs'][-1]['id'])
        assert result['tribes'][0]['reserved'] == {}
        assert result['tribes'][0]['inventory']['timber'] == 40
        assert result['viewer']['reserved'] == {'timber': 10}


def test_goods_go_into_no_pack_but_the_players_own(country_game):
    game = country_game
    carol = add_teammate(game, inventory={'stone': 30})
    seed_goods(game, inventory={'timber': 100}, personal={'timber': 15})
    to_carol = {'item': 'timber', 'quantity': 10, 'destination': 'personal', 'recipient_user_id': carol.pk}
    with freeze_time(game['start']):
        before = fresh(game).state
        for source in ('personal', 'tribe'):
            with pytest.raises(ValidationError, match='your own pack only'):
                act(game, 'transfer_items', source=source, **to_carol)
            assert check(game, source=source, **to_carol)['detail'] == OWN_PACK_ONLY
        after = fresh(game).state
        assert after['players'] == before['players']
        assert after['tribes'][0]['inventory'] == before['tribes'][0]['inventory']

        # Naming oneself changes nothing: goods still come out of the warehouse into the player's own pack
        mine = act(game, 'transfer_items', source='tribe', **{**to_carol, 'recipient_user_id': game['alice'].pk})
        assert mine['viewer']['inventory']['timber'] == 25
        assert fresh(game).state['players'][str(carol.pk)]['inventory'] == {'stone': 30}
        # Nobody is told how much room another player's pack has
        assert all('pack_room' not in member for tribe in mine['tribes'] for member in tribe['members'])


def test_transfer_check_answers_without_moving_goods(country_game):
    game = country_game
    seed_goods(game, personal={'timber': 10})
    leave_room(game, 1, free=5)
    abroad = {'item': 'timber', 'source': 'personal', 'destination': 'tribe', 'recipient_tribe_id': 2}
    with freeze_time(game['start']):
        assert check(game, quantity=5, **abroad) == {'ok': True, 'full': False, 'detail': None}
        assert check(game, quantity=6, **abroad) == {'ok': False, 'full': True, 'detail': services.NO_ROOM}
        assert check(game, quantity=11, item='timber', source='personal', destination='tribe') == {
            'ok': False,
            'full': False,
            'detail': 'Not enough timber.',
        }
        stranger = check(
            game, quantity=1, item='timber', source='personal', destination='personal', recipient_user_id=game['bob'].pk
        )
        assert stranger['detail'] == OWN_PACK_ONLY
        tournament = fresh(game)
        assert tournament.state['players'][str(game['alice'].pk)]['inventory']['timber'] == 10
        assert 'timber' not in tournament.state['tribes'][1]['inventory']

        with pytest.raises(ValidationError, match='room'):
            act(game, 'transfer_items', quantity=6, **abroad)
        act(game, 'transfer_items', quantity=5, **abroad)
        assert fresh(game).state['tribes'][1]['inventory']['timber'] == 5


def test_transfer_check_says_who_cannot_move_goods(country_game):
    game = country_game
    seed_goods(game, personal={'timber': 10})
    outsider = baker.make('users.User')
    with freeze_time(game['start']):
        joined = check(game, user=outsider, item='timber', quantity=1)
        assert joined == {'ok': False, 'full': False, 'detail': 'Join a country before starting work or trades.'}
        tournament = fresh(game)
        tournament.status = 'finished'
        tournament.save(update_fields=['status'])
        assert check(game, item='timber', quantity=1)['detail'] == 'This tournament has ended.'


# A rejected request marks the test's transaction for rollback (DRF does that under ATOMIC_REQUESTS), so each test
# below ends with its only rejected request
def test_transfer_check_endpoint(country_game):
    game = country_game
    seed_goods(game, personal={'timber': 10})
    body = {'tournament_id': game['tournament'].pk, 'item': 'timber', 'quantity': 3, 'destination': 'tribe'}
    client = APIClient()
    client.force_authenticate(game['alice'])
    with freeze_time(game['start']):
        response = client.post(CHECK_URL, body, format='json')
        assert response.status_code == 200, response.data
        assert response.json() == {'ok': True, 'full': False, 'detail': None}
        assert client.post(CHECK_URL, {'item': 'timber'}, format='json').status_code == 400


def test_transfer_check_endpoint_needs_a_signed_in_player(country_game):
    body = {'tournament_id': country_game['tournament'].pk, 'item': 'timber', 'quantity': 3, 'destination': 'tribe'}
    assert APIClient().post(CHECK_URL, body, format='json').status_code in (401, 403)
