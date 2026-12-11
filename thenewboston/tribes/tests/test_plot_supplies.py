"""A plot's reading tells the citizens of the country that holds it what lies in its ground, and nobody else.

A plot holds one amount of each resource found on it. Every gatherer on the plot and every production building on
that resource's ground draws on the same amount.
"""

from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps
from freezegun import freeze_time
from rest_framework.exceptions import ValidationError

from thenewboston.tribes import services, world
from thenewboston.tribes.models import PlotState
from thenewboston.tribes.rules import FINITE

from .test_country_economy import act, add_citizen, fresh, land, resource_plot, seed_goods

migration = import_module('thenewboston.tribes.migrations.0015_one_supply_per_resource')


def read(game, plot, *, user=None, at=None):
    with freeze_time(at or game['start']):
        return services.get_plot(user or game['alice'], game['tournament'].pk, plot['id'])


def supply_of(detail, resource):
    return next(entry for entry in detail['supplies'] if entry['resource'] == resource)


def test_own_plot_lists_one_supply_for_each_resource_in_its_ground(country_game):
    game = country_game
    plot = land(game)
    detail = read(game, plot)
    tiles, supplies = world.layout(fresh(game), plot)
    listed = detail['supplies']
    # One entry for each resource, however many patches of the plot's ground hold it
    assert [entry['resource'] for entry in listed] == list(supplies)
    assert set(supplies) == {tile['resource'] for tile in tiles}
    for entry in listed:
        supply = supplies[entry['resource']]
        assert set(entry) == {
            'resource',
            'remaining',
            'capacity',
            'renewable',
            'tile_yield',
            'regrowth',
            'draw',
            'gatherers',
            'buildings',
        }
        assert entry['capacity'] == supply['capacity']
        # Nothing has been taken yet, so the ground holds all it began with
        assert entry['remaining'] == supply['capacity']
        assert entry['renewable'] == (entry['resource'] not in FINITE)
        assert entry['regrowth'] == (round(supply['regrowth'], 2) if entry['renewable'] else 0)
        assert (entry['draw'], entry['gatherers'], entry['buildings']) == (0, [], 0)


def test_gatherers_show_on_the_supply_they_work_and_it_runs_down(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'stone')
    citizen = add_citizen(game, 'second_gatherer')
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='stone', hours=1, plot_id=plot['id'])
        act(game, 'queue_job', user=citizen, kind='gather', item='stone', hours=1, plot_id=plot['id'])
    detail = read(game, plot)
    worked = supply_of(detail, 'stone')
    assert worked['gatherers'] == sorted([game['alice'].pk, citizen.pk])
    # Two gatherers without tools take ten an hour each
    assert worked['draw'] == 20
    assert worked['regrowth'] == 0 and not worked['renewable']
    others = [entry for entry in detail['supplies'] if entry is not worked]
    assert all(entry['gatherers'] == [] and entry['draw'] == 0 for entry in others)
    later = read(game, plot, at=game['start'] + timedelta(hours=1))
    after = supply_of(later, 'stone')
    # Stone is a fixed amount: what was there at the start stays the measure of what is left
    assert after['capacity'] == worked['capacity']
    assert after['remaining'] == worked['capacity'] - 20
    assert after['gatherers'] == [] and after['draw'] == 0
    # A gather names no place on the plot, and what is left is kept by resource
    assert all('vein_id' not in job for job in fresh(game).state['jobs'])
    assert PlotState.objects.get(tournament=game['tournament'], plot_id=plot['id']).supplies == {
        'stone': worked['capacity'] - 20
    }


def test_a_gather_reaches_all_of_a_resource_the_plot_holds(country_game):
    game = country_game
    tournament = fresh(game)
    # A plot with more than one patch of a resource, whose first patch alone holds less than the whole supply
    plot, resource, first = next(
        (plot, resource, [amount for _, _, found, _, amount in world.patches(tournament, plot) if found == resource][0])
        for plot in tournament.state['plots']
        if plot['tribe_id'] == 1
        for resource, supply in world.layout(tournament, plot)[1].items()
        if sum(found == resource for _, _, found, _, _ in world.patches(tournament, plot)) > 1
    )
    whole = world.supply(tournament, plot, resource)['capacity']
    assert whole > first
    row, _ = PlotState.objects.get_or_create(tournament=tournament, plot_id=plot['id'])
    # Less than one patch's worth has been taken, so more is left than the first patch ever held
    row.supplies[resource] = whole - 1
    row.save()
    assert supply_of(read(game, plot), resource)['remaining'] == whole - 1
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item=resource, hours=1, plot_id=plot['id'])
    assert supply_of(read(game, plot), resource)['gatherers'] == [game['alice'].pk]
    # Land holds no fish, so there is nothing of it to gather here
    with freeze_time(game['start']), pytest.raises(ValidationError, match='Choose a resource present on this plot'):
        act(game, 'queue_job', kind='gather', item='fish', hours=1, plot_id=plot['id'])


def test_an_empty_renewable_supply_gives_up_only_what_grows_back(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'timber')
    tournament = fresh(game)
    supply = world.supply(tournament, plot, 'timber')
    row, _ = PlotState.objects.get_or_create(tournament=tournament, plot_id=plot['id'])
    row.supplies['timber'] = 0
    row.save()
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'])
    worked = supply_of(read(game, plot), 'timber')
    assert worked['remaining'] == 0
    assert worked['regrowth'] == round(supply['regrowth'], 2)
    assert worked['draw'] == min(10, worked['regrowth'])


def test_a_production_building_and_a_gatherer_draw_on_the_same_supply(country_game):
    game = country_game
    plot, tile = resource_plot(game, 'iron_ore')
    seed_goods(game, inventory={'timber': 100, 'stone': 100})
    with freeze_time(game['start']):
        built = act(
            game, 'queue_job', kind='build', item='iron_mine', plot_id=plot['id'], tile_x=tile['x'], tile_y=tile['y']
        )
        # A site still being built takes nothing out of the ground
        assert supply_of(read(game, plot), 'iron_ore')['buildings'] == 0
        act(game, 'speed_up', job_id=built['jobs'][-1]['id'])
    detail = read(game, plot)
    mined = supply_of(detail, 'iron_ore')
    assert mined['buildings'] == 1
    assert mined['gatherers'] == []
    assert mined['draw'] == detail['buildings'][0]['rate']
    assert sum(entry['buildings'] for entry in detail['supplies']) == 1
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='iron_ore', hours=1, plot_id=plot['id'])
    shared = supply_of(read(game, plot), 'iron_ore')
    assert (shared['buildings'], shared['gatherers']) == (1, [game['alice'].pk])
    assert shared['draw'] == pytest.approx(detail['buildings'][0]['rate'] + 10, abs=0.01)
    later = supply_of(read(game, plot, at=game['start'] + timedelta(hours=1)), 'iron_ore')
    assert later['remaining'] == pytest.approx(mined['capacity'] - shared['draw'], abs=0.05)


def test_a_production_building_is_refused_off_its_ground(country_game):
    game = country_game
    plot, tile = resource_plot(game, 'iron_ore')
    seed_goods(game, inventory={'timber': 100, 'stone': 100})
    tournament = fresh(game)
    other = next(t for t in world.layout(tournament, plot)[0] if t['resource'] != 'iron_ore' and t['x'] < 15)
    before = tournament.state['tribes'][0]['inventory'].copy()
    with freeze_time(game['start']):
        with pytest.raises(ValidationError, match='An iron mine must stand on an iron deposit'):
            act(
                game,
                'queue_job',
                kind='build',
                item='iron_mine',
                plot_id=plot['id'],
                tile_x=other['x'],
                tile_y=min(other['y'], 14),
            )
        # A refused order spends nothing and reserves no ground
        assert fresh(game).state['tribes'][0]['inventory'] == before
        assert not [
            entity
            for row in PlotState.objects.filter(tournament=game['tournament'], plot_id=plot['id'])
            for entity in row.buildings
            if entity['item'] == 'iron_mine'
        ]
        act(game, 'queue_job', kind='build', item='iron_mine', plot_id=plot['id'], tile_x=tile['x'], tile_y=tile['y'])


def test_only_citizens_of_the_holding_country_are_told(country_game, api_client_bucky):
    game = country_game
    tournament = fresh(game)
    plot = land(game)
    unclaimed = next(entry for entry in tournament.state['plots'] if entry['tribe_id'] is None)
    # Another country's citizen, on this country's land and on land nobody holds
    assert read(game, plot, user=game['bob'])['supplies'] is None
    assert read(game, unclaimed)['supplies'] is None
    assert read(game, unclaimed, user=game['bob'])['supplies'] is None
    # A spectator
    assert read(game, plot, user=game['admin'])['supplies'] is None
    with freeze_time(game['start']):
        assert services.get_plot(None, tournament.pk, plot['id'])['supplies'] is None
        response = api_client_bucky.get(f'/api/tribes/plots/{plot["id"]}', {'tournament_id': tournament.pk})
    assert response.status_code == 200
    assert len(response.data['supplies']) == len(world.layout(tournament, plot)[1])
    assert all(set(tile) == {'x', 'y', 'terrain'} for tile in response.data['tiles'])


# What was saved while each patch of a plot's ground was a deposit of its own


def test_saved_patch_amounts_add_up_to_one_amount_for_each_worked_resource():
    patches = [
        (0, 0, 'wheat', 1.0, 100),
        (1, 0, 'oil', 1.0, 300),
        (2, 0, 'oil', 2.0, 600),
        (3, 0, 'timber', 1.0, 50),
        (0, 1, 'stone', 1.0, 40),
    ]
    saved = {'1:0': 120.5, '0:1': -0.0000001, 'trace:oil': 37, 'trace:coal': 100}
    # A patch nobody had worked counts as full. Resources nobody had worked are left out, since they are full.
    assert migration.left_by_resource(saved, patches) == {'oil': 720.5, 'stone': 0}
    assert migration.left_by_resource({'trace:timber': 12}, patches) == {}
    assert migration.left_by_resource({}, patches) == {}


def test_saved_plots_and_gathers_are_converted_once(country_game):
    game = country_game
    tournament = fresh(game)
    plot, _ = resource_plot(game, 'stone')
    drawn = world.patches(tournament, plot)
    column, row_number, resource, _, amount = next(patch for patch in drawn if patch[2] == 'stone')
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='stone', hours=1, plot_id=plot['id'])
    tournament = fresh(game)
    tournament.state['jobs'][-1]['vein_id'] = f'{column}:{row_number}'
    tournament.save(update_fields=['state'])
    row = PlotState.objects.get(tournament=tournament, plot_id=plot['id'])
    row.supplies = {f'{column}:{row_number}': amount - 7, 'trace:coal': 80}
    row.save()
    stray = PlotState.objects.create(tournament=tournament, plot_id=999999, supplies={'0:0': 5})
    editor = SimpleNamespace(connection=SimpleNamespace(alias='default'))
    for _ in range(2):
        migration.convert(apps, editor)
        row.refresh_from_db()
        assert row.supplies == {'stone': world.supply(tournament, plot, 'stone')['capacity'] - 7}
        stray.refresh_from_db()
        # A row for a plot the world does not have keeps nothing
        assert stray.supplies == {}
        assert all('vein_id' not in job for job in fresh(game).state['jobs'])
    stray.delete()
    # The game reads what the conversion left
    assert read(game, plot)['supplies'] and (
        supply_of(read(game, plot), 'stone')['remaining'] == world.supply(tournament, plot, 'stone')['capacity'] - 7
    )
