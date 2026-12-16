"""What a leader is shown before removing a citizen: the work that stops, and what comes back or is lost with it."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from freezegun import freeze_time
from rest_framework.test import APIClient

from thenewboston.tribes import membership, services, world
from thenewboston.tribes.models import ActionReceipt, Activity

from .test_country_economy import act, add_citizen, fresh, seed_goods, site

CHECK_URL = '/api/tribes/removals/check'


def check(game, user=None, **data):
    return services.check_removal(user or game['alice'], {'tournament_id': game['tournament'].pk, **data})


def busy_citizen(game):
    """A US citizen with five kinds of unfinished work: two houses, lumber, an upgrade and a land claim."""
    citizen = add_citizen(game, 'builder')
    seed_goods(game, inventory={'timber': 200, 'stone': 200, 'lumber': 20, 'bread': 10})
    tournament = fresh(game)
    tournament.state['players'][str(citizen.pk)]['inventory'] = {'timber': 20, 'stone': 20}
    tournament.save(update_fields=['state'])
    # A plot away from the town with room on its grass for a farm, clear of the corner the houses go on later
    homestead = SimpleNamespace(buildings=[{'id': 0, 'x': 0, 'y': 0, 'size': 4}])
    plot, spot = next(
        (plot, corner)
        for plot in tournament.state['plots']
        if plot['tribe_id'] == 1
        and plot['terrain'] == 'land'
        and plot['id'] != tournament.state['tribes'][0]['capital_id']
        and world.supply(tournament, plot, 'wheat') is not None
        for corner in [site(tournament, plot, 'farm', homestead)]
        if corner
    )
    with freeze_time(game['start']):
        act(game, 'treasury_deposit', amount=services.balance_for(tournament)['land_costs']['tnb'])
        # The leader's farm is ready for the citizen to upgrade an hour later
        act(game, 'queue_job', kind='build', item='farm', plot_id=plot['id'], tile_x=spot[0], tile_y=spot[1])
    return citizen, plot


def queue_work(game, citizen, plot, at):
    building = services.get_plot(game['alice'], game['tournament'].pk, plot['id'])['buildings'][0]
    claim = next(
        target
        for target in fresh(game).state['plots']
        if target['tribe_id'] is None
        and any(own['tribe_id'] == 1 and services.distance(own, target) == 1 for own in fresh(game).state['plots'])
    )
    house = {'kind': 'build', 'item': 'house', 'plot_id': plot['id'], 'tile_y': 0}
    with freeze_time(at):
        act(game, 'queue_job', user=citizen, kind='craft', item='lumber', quantity=5, plot_id=plot['id'])
        act(game, 'queue_job', user=citizen, tile_x=0, source='tribe', **house)
        act(game, 'queue_job', user=citizen, tile_x=2, source='personal', **house)
        act(game, 'queue_job', user=citizen, kind='upgrade', plot_id=plot['id'], building_id=building['id'])
        act(game, 'purchase_land', user=citizen, plot_id=claim['id'])
    return building, claim


def test_removal_check_lists_what_stops_returns_and_is_lost(country_game):
    game = country_game
    citizen, plot = busy_citizen(game)
    ready = game['start'] + timedelta(hours=2)
    building, claim = queue_work(game, citizen, plot, ready)
    recipe = services.RECIPES['lumber']
    costs = services.balance_for(fresh(game))['land_costs']
    # Two lumber are done, so only the materials of the other three are still set aside
    with freeze_time(ready + timedelta(seconds=recipe['seconds'] * 2)):
        answer = check(game, user_id=citizen.pk)
        assert answer['ok'] is True and answer['detail'] is None
        assert answer['member'] == {'id': citizen.pk, 'username': 'builder'}
        lumber, house, own_house, upgrade, settle = answer['work']
        assert (lumber['kind'], lumber['item'], lumber['quantity'], lumber['completed']) == ('craft', 'lumber', 5, 2)
        assert lumber['outcome'] == 'stopped' and lumber['status'] == 'working'
        assert lumber['returned'] == {key: value * 3 for key, value in recipe['inputs'].items()}
        assert (house['outcome'], house['returned'], house['lost']) == ('site_cleared', {'timber': 20, 'stone': 20}, {})
        assert (own_house['source'], own_house['returned']) == ('personal', {})
        assert own_house['lost'] == {'timber': 20, 'stone': 20}
        assert (upgrade['outcome'], upgrade['level'], upgrade['status']) == ('upgrade_stopped', 1, 'queued')
        assert upgrade['returned'] == services.RECIPES[building['item']]['inputs']
        assert (settle['outcome'], settle['plot_id'], settle['returned_tnb']) == (
            'claim_dropped',
            claim['id'],
            costs['tnb'],
        )
        assert answer['returned_tnb'] == costs['tnb']
        assert answer['lost'] == {'timber': 20, 'stone': 20}
        assert settle['returned'] == {item: amount for item, amount in costs.items() if item != 'tnb'}
        # Lumber for three, a house, the upgrade and the claim
        assert answer['returned'] == {'timber': 6 + 20 + 20, 'stone': 20 + 20 + 20, 'lumber': 20, 'bread': 10}


def test_removal_check_matches_what_the_removal_then_does(country_game):
    game = country_game
    citizen, plot = busy_citizen(game)
    ready = game['start'] + timedelta(hours=2)
    queue_work(game, citizen, plot, ready)
    with freeze_time(ready + timedelta(minutes=10)):
        answer = check(game, user_id=citizen.pk)
        before = deepcopy(fresh(game).state)
        act(game, 'remove_member', user_id=citizen.pk)
        after = fresh(game).state
        country, old = after['tribes'][0], before['tribes'][0]
        gained = {
            item: country['inventory'].get(item, 0) - old['inventory'].get(item, 0)
            for item in {*country['inventory'], *old['inventory']}
        }
        assert {item: amount for item, amount in gained.items() if amount} == answer['returned']
        assert country['treasury'] - old['treasury'] == answer['returned_tnb']
        # Nothing went back into the pack, so what the check called lost is gone
        assert after['players'][str(citizen.pk)]['inventory'] == before['players'][str(citizen.pk)]['inventory']
        stopped = {job['id'] for job in after['jobs'] if job['user_id'] == citizen.pk and job['status'] == 'cancelled'}
        assert stopped == {job['id'] for job in answer['work']}
        buildings = services.get_plot(game['alice'], game['tournament'].pk, plot['id'])['buildings']
        assert [(entry['item'], entry['level'], entry['status']) for entry in buildings] == [('farm', 1, 'ready')]
        assert all(target['tribe_id'] != 1 or target in before['plots'] for target in after['plots'])


def test_removal_check_changes_nothing(country_game):
    game = country_game
    citizen, plot = busy_citizen(game)
    queue_work(game, citizen, plot, game['start'] + timedelta(hours=2))
    with freeze_time(game['start'] + timedelta(hours=2, minutes=10)):
        services.advance_tournament(game['tournament'].pk)
        before = deepcopy(fresh(game).state)
        receipts, entries = ActionReceipt.objects.count(), Activity.objects.count()
        assert check(game, user_id=citizen.pk)['ok'] is True
        assert fresh(game).state == before
        assert (ActionReceipt.objects.count(), Activity.objects.count()) == (receipts, entries)
        assert citizen.pk in {member['id'] for member in fresh(game).state['tribes'][0]['members']}


def test_removal_check_for_a_citizen_without_work(country_game):
    game = country_game
    citizen = add_citizen(game, 'idle')
    with freeze_time(game['start']):
        assert check(game, user_id=citizen.pk) == {
            'ok': True,
            'detail': None,
            'member': {'id': citizen.pk, 'username': 'idle'},
            'work': [],
            'returned': {},
            'returned_tnb': 0,
            'lost': {},
        }


def test_removal_check_gives_the_reason_a_removal_would_be_refused(country_game):
    game = country_game
    citizen = add_citizen(game, 'builder')
    with freeze_time(game['start']):
        refused = {'ok': False, 'detail': 'Only the elected leader can do that.'}
        assert check(game, user=citizen, user_id=game['alice'].pk) == refused
        # Another country's leader learns nothing about this country's citizens
        assert check(game, user=game['bob'], user_id=citizen.pk) == {'ok': False, 'detail': 'Member not found.'}
        own = check(game, user_id=game['alice'].pk)
        assert own == {'ok': False, 'detail': 'The leader must wait for a successor before leaving.'}
        tournament = fresh(game)
        membership.configure_elections(tournament, tournament.state['tribes'][0], game['start'])
        tournament.state['tribes'][0]['elections'][0]['closes_at'] = (game['start'] + timedelta(hours=1)).isoformat()
        tournament.save(update_fields=['state'])
        voting = check(game, user_id=citizen.pk)
        assert voting == {'ok': False, 'detail': 'Members cannot be removed while voting is open.'}
        with pytest.raises(services.ValidationError, match='voting is open'):
            act(game, 'remove_member', user_id=citizen.pk)


def test_removal_check_endpoint(country_game):
    game = country_game
    citizen = add_citizen(game, 'builder')
    body = {'tournament_id': game['tournament'].pk, 'user_id': citizen.pk}
    client = APIClient()
    client.force_authenticate(game['alice'])
    with freeze_time(game['start']):
        response = client.post(CHECK_URL, body, format='json')
        assert response.status_code == 200, response.data
        assert response.json()['ok'] is True and response.json()['work'] == []
        client.force_authenticate(citizen)
        assert client.post(CHECK_URL, body, format='json').json()['ok'] is False
        assert client.post(CHECK_URL, {'user_id': citizen.pk}, format='json').status_code == 400


def test_removal_check_endpoint_needs_a_signed_in_player(country_game):
    body = {'tournament_id': country_game['tournament'].pk, 'user_id': country_game['bob'].pk}
    assert APIClient().post(CHECK_URL, body, format='json').status_code in (401, 403)
