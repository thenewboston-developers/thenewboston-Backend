"""Combat lifecycle regressions through the same transactions used by players and the sweep."""

import math
from datetime import timedelta

import pytest
from django.utils.dateparse import parse_datetime
from freezegun import freeze_time
from model_bakery import baker
from rest_framework.exceptions import ValidationError

from thenewboston.notifications.models import Notification
from thenewboston.tribes import services, world
from thenewboston.tribes.models import ActionReceipt, PlotState
from thenewboston.tribes.rules import BUILDINGS, distance

from .test_country_economy import act, fresh, resource_plot, site
from .test_integrity import client_for

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def attack_game(country_game):
    game = country_game
    target_plot, _ = resource_plot(game, 'timber')
    tournament = fresh(game)
    source_plot = next(
        plot
        for plot in tournament.state['plots']
        if plot['tribe_id'] == 1
        and plot['terrain'] == 'land'
        and distance(plot, target_plot) == 1
        and not PlotState.objects.filter(tournament=tournament, plot_id=plot['id']).exists()
    )
    next(plot for plot in tournament.state['plots'] if plot['id'] == target_plot['id'])['tribe_id'] = 2
    for tribe in tournament.state['tribes']:
        tribe['leader_id'] = tribe['members'][0]['id']
        tribe['inventory'].update(
            timber=100, stone=100, lumber=100, iron_ingot=100, stone_block=100, coal=100, oil=100, bread=100
        )
        for election in tribe['elections']:
            election.update(closed=True, winner_id=tribe['leader_id'], outcome='no_votes', votes={})
    tournament.save(update_fields=['state'])
    game.update(source_plot=source_plot['id'], target_plot=target_plot['id'])
    return game


def place(game, item, *, enemy=False, **fields):
    """Arrange a finished object without spending the test's clock constructing it."""
    tournament = fresh(game)
    plot_id = game['target_plot' if enemy else 'source_plot']
    row, _ = PlotState.objects.get_or_create(tournament=tournament, plot_id=plot_id)
    x, y = (len(row.buildings) % 4) * 4, 4
    if BUILDINGS.get(item, {}).get('resource'):
        # A production building works the ground it stands on, where the plot has any of it
        x, y = site(tournament, next(p for p in tournament.state['plots'] if p['id'] == plot_id), item, row) or (x, y)
    entity = services._entity(tournament.state, item, x, y, status='ready')
    entity.update(fields)
    if 'health' not in fields:
        entity.pop('health', None)
    row.buildings.append(entity)
    row.save(update_fields=['buildings'])
    tournament.save(update_fields=['state'])
    return entity['id']


def entity(game, entity_id):
    return next(
        building
        for row in PlotState.objects.filter(tournament=game['tournament'])
        for building in row.buildings
        if building['id'] == entity_id
    )


def view(game, *, user=None):
    return services.get_state(user or game['alice'], game['tournament'].pk)


def launch(game, target, *weapons):
    return act(game, 'launch_attack', target_id=target, unit_ids=list(weapons))


def test_attacks_at_the_same_instant_land_in_launch_order_without_repeated_damage(attack_game):
    game = attack_game
    first = place(game, 'trebuchet')
    second = place(game, 'catapult')
    target = place(game, 'trebuchet', enemy=True)
    wall = place(game, 'fortress', enemy=True, health=30)
    with freeze_time(game['start']):
        launch(game, target, first)
        state = launch(game, target, second)
        launched_ids = [attack['id'] for attack in state['attacks']]
    with freeze_time(game['start'] + timedelta(hours=3)):
        state = view(game)
        attacks = sorted(state['attacks'], key=lambda attack: attack['id'])
        assert [attack['id'] for attack in attacks] == launched_ids
        assert [attack['status'] for attack in attacks] == ['landed', 'landed']
        assert [attack['result']['landed'] for attack in attacks] == [170, 30]
        assert [attack['result']['stopped'] for attack in attacks] == [30, 0]
        assert [attack['result']['wasted'] for attack in attacks] == [0, 50]
        assert entity(game, target)['health'] == entity(game, wall)['health'] == 0
        assert sum(row['score'] for row in state['standings']) == 0
        assert {row['tribe_id']: row['score'] for row in state['standings']} == {1: 200, 2: -200}
        # Reading and sweeping an already-landed attack must not apply it a second time.
        assert view(game)['standings'] == state['standings']


def test_incoming_target_cannot_move_demolish_or_sell_until_landing(attack_game):
    game = attack_game
    weapon = place(game, 'battering_ram')
    target = place(game, 'catapult', enemy=True)
    with freeze_time(game['start']):
        launch(game, target, weapon)
        for action_name, fields in [
            ('deploy', {'unit_id': target, 'plot_id': game['target_plot'], 'tile_x': 4, 'tile_y': 8}),
            ('demolish_building', {'building_id': target, 'plot_id': game['target_plot']}),
            (
                'create_listing',
                {'unit_id': target, 'kind': 'sell', 'item': 'catapult', 'quantity': 1, 'price': 5, 'account': 'tribe'},
            ),
        ]:
            with pytest.raises(ValidationError):
                act(game, action_name, user=game['bob'], **fields)
        public = services.get_state(None, game['tournament'].pk)
        assert public['attacks'][0]['target_id'] == target
        assert public['attacks'][0]['forecast'] == view(game)['attacks'][0]['forecast']
    with freeze_time(game['start'] + timedelta(hours=2)):
        act(game, 'deploy', user=game['bob'], unit_id=target, plot_id=game['target_plot'], tile_x=4, tile_y=8)
        assert entity(game, target)['health'] == 72
        assert entity(game, target)['x'] == 4


def test_lazy_catchup_stops_production_at_landing_and_preserves_collectable_stock(attack_game):
    game = attack_game
    weapon = place(game, 'catapult')
    target = place(game, 'lumber_camp', enemy=True, stored=7)
    tournament = fresh(game)
    plot = next(plot for plot in tournament.state['plots'] if plot['id'] == game['target_plot'])
    row = PlotState.objects.get(tournament=tournament, plot_id=plot['id'])
    # What the camp makes an hour, from the tiles of forest it works
    hourly = world.pace(tournament, plot, row, entity(game, target), world.supply(tournament, plot, 'timber'))
    with freeze_time(game['start']):
        launch(game, target, weapon)
    # The first catch-up is two hours after the hit. Only the two hours before the hit produce goods.
    with freeze_time(game['start'] + timedelta(hours=4)):
        view(game)
        assert entity(game, target)['health'] == 0
        stored = entity(game, target)['stored']
        assert stored == min(100, math.floor(7 + 2 * hourly + 1e-9)) > 7
        before = next(country for country in view(game, user=game['bob'])['tribes'] if country['id'] == 2)
        previous_timber = before['inventory']['timber']
        state = act(game, 'collect_building', user=game['bob'], plot_id=game['target_plot'], building_id=target)
        country = next(country for country in state['tribes'] if country['id'] == 2)
        assert country['inventory']['timber'] == previous_timber + stored
        assert entity(game, target)['stored'] == 0
    with freeze_time(game['start'] + timedelta(hours=5)):
        view(game)
        assert entity(game, target)['stored'] == 0


@pytest.mark.parametrize(('health', 'cost', 'seconds'), [(0, 20, 3600), (101, 7, 1176)])
def test_level_three_repair_uses_latest_upgrade_and_rounds_partial_ingredients(attack_game, health, cost, seconds):
    game = attack_game
    target = place(game, 'lumber_camp', level=3, health=health)
    with freeze_time(game['start']):
        state = act(game, 'queue_job', kind='repair', plot_id=game['source_plot'], building_id=target, source='tribe')
        job = state['jobs'][-1]
        country = next(country for country in state['tribes'] if country['id'] == 1)
        assert country['inventory']['timber'] == 100 - cost
        assert country['inventory']['stone'] == 100 - cost
        assert parse_datetime(job['end_at']) - parse_datetime(job['start_at']) == timedelta(seconds=seconds)
        assert entity(game, target)['health'] == health
    with freeze_time(game['start'] + timedelta(seconds=seconds)):
        view(game)
        assert entity(game, target)['health'] == 150
        assert entity(game, target)['level'] == 3


def test_cancelled_rearm_preserves_weapon_and_paid_completion_does_not_repair_it(attack_game):
    game = attack_game
    weapon = place(game, 'catapult', health=60, armed=False)
    place(game, 'workshop')
    with freeze_time(game['start']):
        state = act(game, 'queue_job', kind='rearm', plot_id=game['source_plot'], building_id=weapon)
        job = state['jobs'][-1]
        assert parse_datetime(job['end_at']) - parse_datetime(job['start_at']) == timedelta(hours=1)
        country = next(country for country in state['tribes'] if country['id'] == 1)
        assert country['inventory']['lumber'] == 90
        assert country['inventory']['iron_ingot'] == 95
        state = act(game, 'cancel_job', job_id=job['id'])
        assert entity(game, weapon)['health'] == 60
        assert entity(game, weapon)['armed'] is False
        country = next(country for country in state['tribes'] if country['id'] == 1)
        assert country['inventory']['lumber'] == country['inventory']['iron_ingot'] == 100
        state = act(game, 'queue_job', kind='rearm', plot_id=game['source_plot'], building_id=weapon)
        act(game, 'speed_up', job_id=state['jobs'][-1]['id'], account='personal', max_price=60)
        assert entity(game, weapon)['armed'] is True
        assert entity(game, weapon)['health'] == 60


def test_legacy_objects_get_health_once_and_old_aims_never_fire_at_tournament_end(attack_game):
    game = attack_game
    weapon = place(game, 'catapult', target_id=2)
    target = place(game, 'lumber_camp', enemy=True, level=3)
    constructing = place(game, 'trebuchet', enemy=True, status='constructing')
    with freeze_time(game['start']):
        state = view(game)
        assert next(unit for unit in state['units'] if unit['id'] == weapon)['armed'] is True
        assert entity(game, weapon)['health'] == 80
        assert entity(game, weapon).get('target_id') is None
        detail = services.get_plot(game['bob'], game['tournament'].pk, game['target_plot'])
        assert next(row for row in detail['buildings'] if row['id'] == target)['max_health'] == 150
        assert next(row for row in detail['buildings'] if row['id'] == constructing)['targetable'] is False
    with freeze_time(game['tournament'].ends_at):
        state = view(game)
        assert state['tournament']['status'] == 'finished'
        assert entity(game, target)['health'] == 150
        assert state['attacks'] == []
        assert all(row['score'] == 0 for row in state['standings'])


def test_preview_is_exact_read_only_and_requires_the_attacking_leader(attack_game):
    game = attack_game
    weapon = place(game, 'catapult')
    target = place(game, 'lumber_camp', enemy=True)
    place(game, 'fortress', enemy=True, health=30)
    data = {'tournament_id': game['tournament'].pk, 'target_id': target, 'unit_ids': [weapon]}
    with freeze_time(game['start']):
        before = view(game)
        receipts = ActionReceipt.objects.filter(tournament=game['tournament']).count()
        response = client_for(game['alice']).post('/api/tribes/attacks/check', data, format='json')
        assert response.status_code == 200, response.data
        assert {key: response.data[key] for key in ('sent', 'stopped', 'landed', 'wasted', 'score')} == {
            'sent': 80,
            'stopped': 30,
            'landed': 50,
            'wasted': 0,
            'score': 50,
        }
        assert response.data['ammunition'] == {'lumber': 10, 'iron_ingot': 5}
        assert response.data['distance'] == 1
        assert parse_datetime(response.data['lands_at']) == game['start'] + timedelta(hours=2)
        after = view(game)
        assert after['attacks'] == before['attacks'] == []
        assert after['units'] == before['units']
        assert after['viewer']['inventory'] == before['viewer']['inventory']
        assert ActionReceipt.objects.filter(tournament=game['tournament']).count() == receipts
        assert client_for().post('/api/tribes/attacks/check', data, format='json').status_code in (401, 403)
        stranger = baker.make('users.User', is_active=True)
        assert client_for(stranger).post('/api/tribes/attacks/check', data, format='json').status_code in (400, 403)
        assert client_for(game['bob']).post('/api/tribes/attacks/check', data, format='json').status_code in (400, 403)


def test_attack_notifications_reach_all_citizens_once_and_replace_incoming_at_landing(attack_game, monkeypatch):
    game = attack_game
    sent = []
    monkeypatch.setattr(Notification, 'stream', lambda notice: sent.append(notice.pk))
    attacker_citizen = baker.make('users.User', username='attacker_citizen', is_active=True)
    defender_citizen = baker.make('users.User', username='defender_citizen', is_active=True)
    tournament = fresh(game)
    for tribe, user in zip(tournament.state['tribes'], (attacker_citizen, defender_citizen)):
        tribe['members'].append({'id': user.pk, 'username': user.username})
        tribe['shelter'] += 1
        tournament.state['players'][str(user.pk)] = {
            'id': user.pk,
            'username': user.username,
            'inventory': {},
            'production': {},
        }
    tournament.save(update_fields=['state'])
    weapon = place(game, 'catapult')
    target = place(game, 'lumber_camp', enemy=True)
    with freeze_time(game['start']):
        attack_id = launch(game, target, weapon)['attacks'][0]['id']
        notices = Notification.objects.filter(payload__attack_id=attack_id)
        incoming = list(notices.filter(payload__notification_type='TRIBES_ATTACK_INCOMING'))
        assert {notice.owner_id for notice in incoming} == {game['bob'].pk, defender_citizen.pk}
        assert all(notice.payload['sent'] == 80 and notice.payload['target_id'] == target for notice in incoming)
        view(game)
        view(game)
        assert notices.count() == 2
    with freeze_time(game['start'] + timedelta(hours=2)):
        state = view(game)
        assert not notices.filter(payload__notification_type='TRIBES_ATTACK_INCOMING').exists()
        landed = list(notices.filter(payload__notification_type='TRIBES_ATTACK_LANDED'))
        assert {notice.owner_id for notice in landed} == {
            game['alice'].pk,
            game['bob'].pk,
            attacker_citizen.pk,
            defender_citizen.pk,
        }
        assert all(notice.payload['result'] == state['attacks'][0]['result'] for notice in landed)
        view(game)
        services.advance_tournament(game['tournament'].pk)
        assert notices.count() == 4
        assert all(sent.count(notice.pk) == 1 for notice in [*incoming, *landed])


def test_repairs_during_flight_update_both_forecasts_and_landing_uses_repaired_defense(attack_game):
    game = attack_game
    weapon = place(game, 'siege_tower')
    target = place(game, 'catapult', enemy=True)
    wall = place(game, 'stone_wall', enemy=True, health=0)
    with freeze_time(game['start']):
        state = launch(game, target, weapon)
        assert state['attacks'][0]['forecast']['landed'] == 80
        state = act(game, 'queue_job', user=game['bob'], kind='repair', plot_id=game['target_plot'], building_id=wall)
        completion = parse_datetime(state['jobs'][-1]['end_at'])
        assert completion == game['start'] + timedelta(hours=1)
        assert state['attacks'][0]['forecast']['stopped'] == 0
    with freeze_time(completion):
        attacker = view(game)['attacks'][0]['forecast']
        defender = view(game, user=game['bob'])['attacks'][0]['forecast']
        assert attacker == defender
        assert (attacker['stopped'], attacker['landed'], attacker['target_remaining']) == (100, 50, 30)
    with freeze_time(game['start'] + timedelta(hours=2)):
        state = view(game)
        assert state['attacks'][0]['result'] == attacker
        assert entity(game, target)['health'] == 30
        assert entity(game, wall)['health'] == 0


def test_attack_arriving_at_cutoff_lands_and_one_arriving_later_is_rejected_atomically(attack_game):
    game = attack_game
    weapon = place(game, 'catapult')
    target = place(game, 'catapult', enemy=True)
    deadline = game['start'] + timedelta(hours=2)
    tournament = fresh(game)
    tournament.ends_at = deadline
    tournament.save(update_fields=['ends_at'])
    with freeze_time(game['start'] + timedelta(seconds=1)):
        with pytest.raises(ValidationError, match='after the tournament ends'):
            launch(game, target, weapon)
        assert view(game)['attacks'] == []
        assert entity(game, weapon)['armed'] is True
    # Move the deadline one second later, so launching now arrives exactly at the cutoff.
    tournament = fresh(game)
    tournament.ends_at = deadline + timedelta(seconds=1)
    tournament.save(update_fields=['ends_at'])
    with freeze_time(game['start'] + timedelta(seconds=1)):
        state = launch(game, target, weapon)
        assert parse_datetime(state['attacks'][0]['lands_at']) == tournament.ends_at
    with freeze_time(tournament.ends_at):
        state = view(game)
        assert state['tournament']['status'] == 'finished'
        assert state['attacks'][0]['status'] == 'landed'
        assert {row['tribe_id']: row['score'] for row in state['standings']} == {1: 80, 2: -80}
        assert state['battle']['standings'] == state['standings']


@pytest.mark.parametrize('invalid', ['duplicate', 'unarmed', 'knocked_out', 'constructing', 'listed', 'leaderless'])
def test_rejected_launch_never_spends_another_weapons_ammunition(attack_game, invalid):
    game = attack_game
    first = place(game, 'scorpion')
    attributes = {
        'unarmed': {'armed': False},
        'knocked_out': {'health': 0},
        'constructing': {'status': 'constructing'},
        'listed': {'listing_id': 999},
    }.get(invalid, {})
    second = place(game, 'scorpion', **attributes)
    target = place(game, 'catapult', enemy=True)
    if invalid == 'leaderless':
        tournament = fresh(game)
        tournament.state['tribes'][0]['leader_id'] = None
        tournament.save(update_fields=['state'])
    with freeze_time(game['start']):
        from rest_framework.exceptions import PermissionDenied

        receipts = ActionReceipt.objects.filter(tournament=game['tournament']).count()
        with pytest.raises((ValidationError, PermissionDenied)):
            launch(game, target, first, first if invalid == 'duplicate' else second)
        assert view(game)['attacks'] == []
        assert entity(game, first)['armed'] is True
        assert ActionReceipt.objects.filter(tournament=game['tournament']).count() == receipts


def test_queued_partial_repair_only_restores_the_health_paid_for_before_a_later_hit(attack_game):
    game = attack_game
    weapon = place(game, 'catapult')
    target = place(game, 'bombard', enemy=True, health=399)
    with freeze_time(game['start']):
        act(game, 'queue_job', user=game['bob'], kind='gather', item='timber', hours=3, plot_id=game['target_plot'])
        state = act(game, 'queue_job', user=game['bob'], kind='repair', plot_id=game['target_plot'], building_id=target)
        completion = parse_datetime(state['jobs'][-1]['end_at'])
        assert completion == game['start'] + timedelta(hours=3, seconds=27)
        launch(game, target, weapon)
    with freeze_time(game['start'] + timedelta(hours=2)):
        view(game)
        assert entity(game, target)['health'] == 319
    with freeze_time(completion):
        view(game)
        assert entity(game, target)['health'] == 320


def test_finishing_an_upgrade_after_a_knockout_keeps_the_building_knocked_out(attack_game):
    game = attack_game
    weapon = place(game, 'catapult')
    target = place(game, 'lumber_camp', enemy=True)
    with freeze_time(game['start']):
        act(game, 'queue_job', user=game['bob'], kind='gather', item='timber', hours=2, plot_id=game['target_plot'])
        state = act(
            game, 'queue_job', user=game['bob'], kind='upgrade', plot_id=game['target_plot'], building_id=target
        )
        assert parse_datetime(state['jobs'][-1]['end_at']) == game['start'] + timedelta(hours=3)
        launch(game, target, weapon)
    with freeze_time(game['start'] + timedelta(hours=2)):
        view(game)
        assert (entity(game, target)['level'], entity(game, target)['health']) == (1, 0)
    with freeze_time(game['start'] + timedelta(hours=3)):
        view(game)
        assert (entity(game, target)['level'], entity(game, target)['health']) == (2, 0)
        with pytest.raises(ValidationError):
            act(game, 'queue_job', user=game['bob'], kind='upgrade', plot_id=game['target_plot'], building_id=target)
