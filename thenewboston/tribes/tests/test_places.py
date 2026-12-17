"""Every store is a building on the map, every good goes to a place its owner can predict, and whatever stands on a
tile is built on that tile."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.utils.dateparse import parse_datetime
from freezegun import freeze_time
from rest_framework.exceptions import PermissionDenied, ValidationError

from thenewboston.tribes import services, world
from thenewboston.tribes.accounting import verify_accounting
from thenewboston.tribes.models import Activity, PlotState
from thenewboston.tribes.rules import (
    BUILDINGS,
    CRAFTED,
    DEFENSES,
    FACILITIES,
    FOOD,
    LEGACY_RECIPES,
    PLACED,
    RECIPES,
    STORE_ROOM,
    TOWN,
    TRADE_ITEMS,
    UNITS,
    UNLEVELLED,
    catalog,
    store_capacity,
    store_for,
)

from .test_country_economy import (
    act,
    add_citizen,
    crowded_game,
    fresh,
    houses,
    land,
    resource_plot,
    seed_goods,
    site,
)


def own(state, country_id=1):
    return next(country for country in state['tribes'] if country['id'] == country_id)


def standing(tournament, country_id=1):
    """Everything standing on a country's land, as (plot, entity)."""
    plots = {p['id']: p for p in tournament.state['plots'] if p['tribe_id'] == country_id}
    return [
        (plots[row.plot_id], entity)
        for row in PlotState.objects.filter(tournament=tournament, plot_id__in=plots).order_by('plot_id')
        for entity in row.buildings
    ]


def tiles_of(entity):
    return {(entity['x'] + dx, entity['y'] + dy) for dx in range(entity['size']) for dy in range(entity['size'])}


def veins(tournament, plot):
    """The tiles of a plot whose ground holds a mineral."""
    return {(t['x'], t['y']) for t in world.layout(tournament, plot)[0] if t['resource'] in world.FINITE}


def assert_town(tournament, country):
    """The country has one of each town building, finished and clear of everything else. They stand on the capital
    whenever any home land plot has the clear ground for all of them, and on a mineral vein only where the home land
    has no clear ground left for them. A house never stands on one."""
    home = world.founding_plots(tournament.state['plots'], country)
    capital = home[0]
    assert country['capital_id'] == capital['id']
    built = standing(tournament, country['id'])
    empty = SimpleNamespace(buildings=[])
    together = any(world.holds_town(tournament, plot, empty) for plot in home)
    assert world.holds_town(tournament, capital, empty) == together
    rows = {p['id']: SimpleNamespace(buildings=[e for owner, e in built if owner['id'] == p['id']]) for p in home}
    for item in TOWN:
        [(plot, entity)] = [(plot, entity) for plot, entity in built if entity['item'] == item]
        assert plot['id'] == capital['id'] or not together
        assert plot['id'] in rows
        assert (entity['size'], entity['level'], entity['status']) == (BUILDINGS[item]['size'], 1, 'ready')
        if tiles_of(entity) & veins(tournament, plot):
            assert not together
            assert not any(world.town_sites(tournament, p, rows[p['id']], entity['size']) for p in home)
    for plot in {plot['id']: plot for plot, _ in built}.values():
        covered = [tile for owner, entity in built if owner['id'] == plot['id'] for tile in tiles_of(entity)]
        assert len(covered) == len(set(covered))
    for plot, entity in built:
        assert entity['item'] != 'house' or not tiles_of(entity) & veins(tournament, plot)


def finish_now(game, state):
    """Pay to finish the building work queued last."""
    return act(game, 'speed_up', job_id=state['jobs'][-1]['id'])


def build(game, item, plot, x, y, **data):
    state = act(game, 'queue_job', kind='build', item=item, plot_id=plot['id'], tile_x=x, tile_y=y, **data)
    return state, state['jobs'][-1]


def facility(game, item, x=6, y=6):
    """Give the United States a finished furnace or workshop."""
    seed_goods(game, inventory={'timber': 20, 'stone': 20})
    state, job = build(game, item, land(game), x, y)
    finish_now(game, state)
    return job['building_id']


# The town


def test_every_country_starts_with_its_town_on_a_capital_that_never_changes(country_game):
    game = country_game
    tournament = fresh(game)
    for country in tournament.state['tribes']:
        assert_town(tournament, country)
        assert country['shelter'] == len(country['members']) == len(houses(tournament, country['id'])) == 1
    state = services.get_state(game['alice'], tournament.pk)
    capital = world.founding_plots(tournament.state['plots'], tournament.state['tribes'][0])[0]
    summary = next(plot for plot in state['plots'] if plot['id'] == capital['id'])
    # The town stands on the capital. The house does too, unless the town took the last of its clear ground.
    assert sorted(set(summary['buildings']) - {'house'}) == sorted(TOWN)
    # A citizen is told where their own country's buildings stand, and every capital is public
    assert [country['capital_id'] for country in state['tribes']] == [
        country['capital_id'] for country in tournament.state['tribes']
    ]
    sites = own(state)['sites']
    assert set(sites) == {*TOWN, *FACILITIES}
    assert all(sites[item] is None for item in FACILITIES)
    for item in TOWN:
        assert sites[item]['plot_id'] == capital['id'] and (sites[item]['level'], sites[item]['status']) == (1, 'ready')
    assert own(state, 2)['sites'] is None and own(state, 2)['output'] is None
    # Land gained nearer the middle of the country does not move the capital
    for plot in tournament.state['plots']:
        if plot['country_code'] == 'US' and plot['terrain'] == 'land' and plot['tribe_id'] is None:
            plot['tribe_id'] = 1
    assert world.founding_plots(tournament.state['plots'], tournament.state['tribes'][0])[0]['id'] == capital['id']


def test_the_capital_is_the_plot_nearest_the_middle_that_has_ground_for_the_town(country_game, monkeypatch):
    tournament = fresh(country_game)
    country = deepcopy(tournament.state['tribes'][0])
    del country['capital_id']
    nearest, second, *_ = world.founding_plots(tournament.state['plots'], country)
    PlotState.objects.filter(tournament=tournament).delete()
    monkeypatch.setattr(world, 'holds_town', lambda tournament, plot, row: plot['id'] != nearest['id'])
    services._found_town(tournament, country)
    assert country['capital_id'] == second['id']
    # With clear ground nowhere, the capital is the plot nearest the middle after all
    del country['capital_id']
    monkeypatch.setattr(world, 'holds_town', lambda tournament, plot, row: False)
    services._found_town(tournament, country)
    assert country['capital_id'] == nearest['id']


def test_a_larger_country_fills_its_capital_before_housing_elsewhere_clear_of_minerals(db):
    tournament = crowded_game('US', 7)
    country = tournament.state['tribes'][0]
    assert_town(tournament, country)
    homes = houses(tournament, 1)
    assert country['shelter'] == len(country['members']) == len(homes) == 7
    if any(plot['id'] != country['capital_id'] for plot, _ in homes):
        # Additional mineral deposits can fill the capital. Houses spread to the
        # next home plot only after every habitable capital site has been used.
        capital = next(plot for plot in tournament.state['plots'] if plot['id'] == country['capital_id'])
        row = PlotState.objects.get(tournament=tournament, plot_id=capital['id'])
        assert world.town_sites(tournament, capital, row, 2) == []
    assert len({house['id'] for _, house in homes}) == 7


@pytest.mark.parametrize('code', ['RU', 'UA', 'IL', 'PS', 'EG', 'CL', 'CD', 'GN', 'NE', 'KZ', 'AU'])
def test_added_countries_start_with_town_housing_and_food(code, db):
    tournament = crowded_game(code, 1)
    country = tournament.state['tribes'][0]
    assert_town(tournament, country)
    assert country['shelter'] == len(houses(tournament, country['id'])) == 1
    food = 'smoked_fish' if code == 'CL' else 'bread'
    assert country['inventory'][food] == 9
    assert country['capital_id'] is not None


def test_a_country_too_crowded_for_its_capital_houses_the_rest_on_its_other_land(db):
    # Venezuela has two land plots. Its town takes the capital first, and thirty houses go on to the other plot.
    tournament = crowded_game('VE', 30)
    country = tournament.state['tribes'][0]
    capital, other = world.founding_plots(tournament.state['plots'], country)
    assert_town(tournament, country)
    homes = houses(tournament, 1)
    if not world.holds_town(tournament, capital, SimpleNamespace(buildings=[])):
        return  # ground too rich in minerals for a town: the houses stand wherever the country buildings left room
    # Every citizen has a house even where the land cannot show them all: the town can leave as little clear ground
    # as one cell, which is four houses
    assert country['shelter'] == 30
    assert len(homes) <= 30
    assert {plot['id'] for plot, _ in homes} <= {capital['id'], other['id']}
    if len(homes) < 30 or any(plot['id'] == other['id'] for plot, _ in homes):
        row = PlotState.objects.get(tournament=tournament, plot_id=capital['id'])
        assert world.town_sites(tournament, capital, row, 2) == []
    if len(homes) < 30:
        row = PlotState.objects.get(tournament=tournament, plot_id=other['id'])
        assert world.town_sites(tournament, other, row, 2) == []


def test_home_land_too_rich_in_minerals_for_the_town_still_gets_all_of_it(db, monkeypatch):
    # Every patch of ground that is drawn holds stone, so each of Venezuela's two home plots has clear ground in its
    # north-west cell alone: room for the warehouse and the food store, and for none of the other four
    monkeypatch.setattr(world.random.Random, 'choices', lambda *args, **kwargs: ['stone'])
    tournament = crowded_game('VE', 1)
    country = tournament.state['tribes'][0]
    capital, other = world.founding_plots(tournament.state['plots'], country)
    empty = SimpleNamespace(buildings=[])
    assert not world.holds_town(tournament, capital, empty) and not world.holds_town(tournament, other, empty)
    assert_town(tournament, country)
    built = {entity['item']: (plot, entity) for plot, entity in standing(tournament)}
    # The two that fit stand on clear ground, one on each plot
    for item, home in (('warehouse', capital), ('food_store', other)):
        plot, entity = built[item]
        assert (plot['id'], entity['x'], entity['y']) == (home['id'], 0, 0)
        assert not tiles_of(entity) & veins(tournament, plot)
    # The rest stand together on the capital's nearest vein rather than nowhere
    assert [(built[item][0]['id'], built[item][1]['x'], built[item][1]['y']) for item in UNLEVELLED] == [
        (capital['id'], 4, 0),
        (capital['id'], 6, 0),
        (capital['id'], 4, 2),
        (capital['id'], 6, 2),
    ]
    assert all(tiles_of(built[item][1]) & veins(tournament, capital) for item in UNLEVELLED)
    # A house never stands on a vein, so the citizen's is counted without standing on the map
    assert country['shelter'] == 1 and houses(tournament, 1) == []


def test_the_town_can_be_neither_built_again_nor_demolished(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 200, 'stone': 200})
    plot = land(game)
    sites = own(services.get_state(game['alice'], game['tournament'].pk))['sites']
    with freeze_time(game['start']):
        for item in TOWN:
            with pytest.raises(ValidationError, match='Another cannot be built'):
                build(game, item, plot, 0, 0)
            site = sites[item]
            with pytest.raises(ValidationError, match='cannot be demolished'):
                act(game, 'demolish_building', plot_id=site['plot_id'], building_id=site['id'])
        # The house stands beside the town, unless the town took the last of the capital's clear ground
        [(home, house)] = houses(fresh(game), 1)
        with pytest.raises(ValidationError, match='cannot be demolished'):
            act(game, 'demolish_building', plot_id=home['id'], building_id=house['id'])
        for item in ('house', *UNLEVELLED):
            where = {'plot_id': home['id'], 'id': house['id']} if item == 'house' else sites[item]
            refusal = 'Houses, the treasury, the shipping depot, the marketplace and the town hall do not upgrade'
            with pytest.raises(ValidationError, match=refusal):
                act(game, 'queue_job', kind='upgrade', plot_id=where['plot_id'], building_id=where['id'])
        # The ground the town stands on is taken like any other
        capital = next(p for p in fresh(game).state['plots'] if p['id'] == sites['warehouse']['plot_id'])
        with pytest.raises(ValidationError, match='occupied'):
            build(game, 'farm', capital, sites['warehouse']['x'], sites['warehouse']['y'])
    assert catalog()['town'] == list(TOWN)
    assert list(TOWN) == ['warehouse', 'food_store', 'treasury', 'shipping_depot', 'marketplace', 'town_hall']
    assert catalog()['unlevelled'] == list(UNLEVELLED) == ['treasury', 'shipping_depot', 'marketplace', 'town_hall']


def test_a_game_already_under_way_gets_a_town_building_it_began_without(country_game):
    game = country_game
    tournament = fresh(game)
    assert tournament.state['town'] == list(TOWN)
    # A game that began before the shipping depot, the marketplace and the town hall existed: none stands anywhere,
    # and the game has not heard of them
    late = ('shipping_depot', 'marketplace', 'town_hall')
    for row in PlotState.objects.filter(tournament=tournament):
        row.buildings = [entity for entity in row.buildings if entity['item'] not in late]
        row.save()
    tournament.state['town'] = ['warehouse', 'food_store', 'treasury']
    tournament.save(update_fields=['state'])
    before = {country['id']: standing(fresh(game), country['id']) for country in tournament.state['tribes']}
    assert not any(entity['item'] in late for built in before.values() for _, entity in built)
    with freeze_time(game['start'] + timedelta(minutes=1)):
        services.advance_tournament(tournament.pk)
    tournament = fresh(game)
    assert tournament.state['town'] == list(TOWN)
    for country in tournament.state['tribes']:
        # Each country has the three on its capital, and everything that stood before stands where it did
        assert_town(tournament, country)
        after = standing(tournament, country['id'])
        assert [entity for _, entity in after if entity['item'] not in late] == [
            entity for _, entity in before[country['id']]
        ]
    sites = own(services.get_state(game['alice'], tournament.pk))['sites']
    for item in late:
        site = sites[item]
        assert (site['plot_id'], site['level'], site['status']) == (
            tournament.state['tribes'][0]['capital_id'],
            1,
            'ready',
        )
    # The map is looked at once. A game that has founded its town is left as it is.
    with freeze_time(game['start'] + timedelta(minutes=2)):
        services.advance_tournament(tournament.pk)
    assert [standing(fresh(game), country['id']) for country in tournament.state['tribes']] == [
        standing(tournament, country['id']) for country in tournament.state['tribes']
    ]


def test_all_of_a_countrys_room_comes_from_the_levels_of_its_two_stores(country_game):
    game = country_game
    assert [store_capacity('warehouse', level) for level in range(1, 6)] == [10_000, 20_000, 30_000, 40_000, 50_000]
    assert [store_capacity('food_store', level) for level in range(1, 6)] == [5_000, 10_000, 15_000, 20_000, 25_000]
    # A country that began with many citizens has a larger food store, and each level still adds the same
    assert [store_capacity('food_store', level, 400) for level in (1, 2, 5)] == [6_000, 11_000, 26_000]
    assert store_capacity('warehouse', 1, 400) == 10_000
    assert (catalog()['store_room'], catalog()['food_room_per_founder']) == (
        {'warehouse': 10_000, 'food_store': 5_000},
        15,
    )
    assert {item for item in TRADE_ITEMS if store_for(item) == 'food_store'} == FOOD
    seed_goods(game, inventory={'timber': 100, 'stone': 100})
    with freeze_time(game['start']):
        state = services.get_state(game['alice'], game['tournament'].pk)
        storage, sites = own(state)['storage'], own(state)['sites']
        assert (storage['materials']['capacity'], storage['food']['capacity']) == (10_000, 5_000)
        for item, kind, room in (('warehouse', 'materials', 20_000), ('food_store', 'food', 10_000)):
            site = sites[item]
            state = act(game, 'queue_job', kind='upgrade', plot_id=site['plot_id'], building_id=site['id'])
            # The store keeps working while it is upgraded, at the room it has
            assert own(state)['storage'][kind]['capacity'] == room - STEP[item]
            state = finish_now(game, state)
            assert own(state)['storage'][kind]['capacity'] == room
            assert own(state)['sites'][item]['level'] == 2
        # Level five is the last
        tournament = fresh(game)
        row = PlotState.objects.get(tournament=tournament, plot_id=sites['warehouse']['plot_id'])
        next(entity for entity in row.buildings if entity['item'] == 'warehouse')['level'] = 5
        row.save()
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert own(state)['storage']['materials']['capacity'] == 50_000
        with pytest.raises(ValidationError, match='below its maximum level'):
            site = sites['warehouse']
            act(game, 'queue_job', kind='upgrade', plot_id=site['plot_id'], building_id=site['id'])


STEP = {'warehouse': 10_000, 'food_store': 5_000}


@pytest.mark.parametrize(
    ('store', 'kind', 'item', 'building', 'old_capacity', 'new_capacity'),
    [
        ('warehouse', 'materials', 'timber', 'lumber_camp', 1000, 10_000),
        ('food_store', 'food', 'wheat', 'farm', 500, 5_000),
    ],
)
def test_existing_full_stores_gain_room_for_transfers_and_collection(
    country_game, monkeypatch, store, kind, item, building, old_capacity, new_capacity
):
    game = country_game
    production(game, [(building, 100)])
    with freeze_time(game['start']):
        with monkeypatch.context() as old_rules:
            old_rules.setitem(STORE_ROOM, store, old_capacity)
            state = services.get_state(game['alice'], game['tournament'].pk)
            used = own(state)['storage'][kind]['used']
            seed_goods(game, inventory={item: old_capacity - used}, personal={item: 25})
            state = services.get_state(game['alice'], game['tournament'].pk)
            site = own(state)['sites'][store]
            assert own(state)['storage'][kind] == {'used': old_capacity, 'capacity': old_capacity}
            with pytest.raises(ValidationError, match='room'):
                act(game, 'transfer_items', item=item, quantity=25, source='personal', destination='tribe')

        # The same level-one store gets its extra room as soon as the rules change, with no migration or upgrade.
        state = act(game, 'transfer_items', item=item, quantity=25, source='personal', destination='tribe')
        assert own(state)['sites'][store] == site
        assert own(state)['storage'][kind] == {'used': old_capacity + 25, 'capacity': new_capacity}
        assert state['viewer']['inventory'].get(item, 0) == 0
        state = act(game, 'collect_all', store=store)
        assert own(state)['storage'][kind] == {'used': old_capacity + 125, 'capacity': new_capacity}
        assert all(row['stored'] == 0 for row in own(state)['output'] if row['store'] == store)


def test_a_country_has_at_most_one_furnace_and_one_workshop(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 200, 'stone': 200})
    plot = land(game)
    with freeze_time(game['start']):
        for item, x in (('furnace', 0), ('workshop', 4)):
            state, job = build(game, item, plot, x, 0)
            # One that is still going up counts
            with pytest.raises(ValidationError, match='can have only one'):
                build(game, item, plot, x, 8)
            state = finish_now(game, state)
            assert own(state)['sites'][item]['id'] == job['building_id']
            with pytest.raises(ValidationError, match='can have only one'):
                build(game, item, plot, x, 8)
    assert catalog()['facilities'][:2] == ['furnace', 'workshop']
    assert set(catalog()['facilities']) == set(FACILITIES)


# Gathering


def test_gathered_goods_always_arrive_in_the_gatherers_pack_as_they_are_gathered(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'timber')
    with freeze_time(game['start']):
        # Asking for the country's stores changes nothing: gathering never chooses where it delivers
        state = act(game, 'queue_job', kind='gather', item='timber', hours=2, plot_id=plot['id'], destination='tribe')
        job = state['jobs'][-1]
        assert (job['source'], job['destination'], job['expected_amount']) == ('personal', 'personal', 20)
    with freeze_time(game['start'] + timedelta(minutes=30)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert state['viewer']['inventory']['timber'] == 5
        assert state['jobs'][-1]['completed'] == 5
        assert own(state)['inventory'].get('timber', 0) == 0
    with freeze_time(game['start'] + timedelta(hours=2)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert state['viewer']['inventory']['timber'] == 20
        assert own(state)['inventory'].get('timber', 0) == 0
        assert (state['jobs'][-1]['status'], state['jobs'][-1].get('stopped')) == ('completed', None)


def test_a_gather_stops_when_the_pack_is_full_and_the_rest_of_the_queue_moves_up(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'timber')
    # 90 of the pack's 100 spaces are taken, and two hours would bring in 20 timber
    seed_goods(game, inventory={'timber': 10}, personal={'stone': 90})
    with freeze_time(game['start']):
        gather = act(game, 'queue_job', kind='gather', item='timber', hours=2, plot_id=plot['id'])['jobs'][-1]
        craft = act(game, 'queue_job', kind='craft', item='lumber', quantity=5)['jobs'][-1]
        assert craft['start_at'] == gather['end_at']
    once, frequent = deepcopy(fresh(game)), deepcopy(fresh(game))
    with freeze_time(game['start'] + timedelta(hours=3)):
        state = services.get_state(game['alice'], game['tournament'].pk)
    stopped = next(job for job in state['jobs'] if job['id'] == gather['id'])
    moved = next(job for job in state['jobs'] if job['id'] == craft['id'])
    full_at = game['start'] + timedelta(hours=1)
    # The gather ends the moment the pack is full, keeps its 10 timber and does not come back
    assert (stopped['status'], stopped['stopped'], stopped['completed']) == ('completed', 'pack_full', 10)
    assert parse_datetime(stopped['end_at']) == full_at
    assert state['viewer']['inventory']['timber'] == 10
    assert state['viewer']['storage'] == {'used': 100, 'capacity': 100}
    # Nothing spilled into the country's stores
    assert own(state)['inventory']['timber'] == 0 and own(state)['inventory']['lumber'] == 5
    # The lumber behind it started when the gather stopped, as long as it was
    assert parse_datetime(moved['start_at']) == full_at
    assert parse_datetime(moved['end_at']) == full_at + timedelta(minutes=10)
    assert moved['status'] == 'completed'
    # However often the game is caught up, the gather stops at the same moment with the same timber
    services._produce(once, game['start'] + timedelta(hours=3))
    for minute in range(7, 181, 7):
        services._produce(frequent, game['start'] + timedelta(minutes=minute))
    for tournament in (once, frequent):
        job = next(job for job in tournament.state['jobs'] if job['id'] == gather['id'])
        assert (job['status'], job['stopped'], job['completed']) == ('completed', 'pack_full', 10)
        assert parse_datetime(job['end_at']) == full_at
        assert tournament.state['players'][str(game['alice'].pk)]['inventory']['timber'] == 10
    assert Activity.objects.filter(
        tournament=game['tournament'], text='gathered 10 timber and stopped: their pack was full.', topic='work'
    ).exists()


def test_a_gather_that_starts_with_a_full_pack_ends_at_once_and_does_not_resume(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'timber')
    seed_goods(game, personal={'stone': 100})
    with freeze_time(game['start']):
        state = act(game, 'queue_job', kind='gather', item='timber', hours=2, plot_id=plot['id'])
        job = state['jobs'][-1]
        assert (job['status'], job['stopped'], job['completed']) == ('completed', 'pack_full', 0)
        assert parse_datetime(job['end_at']) == game['start']
        # Making room afterwards does not bring the gather back
        act(game, 'transfer_items', item='stone', quantity=50, source='personal', destination='tribe')
    with freeze_time(game['start'] + timedelta(hours=2)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert state['viewer']['inventory'].get('timber', 0) == 0
        assert state['viewer']['storage']['used'] == 50
    # A gather waiting behind other work ends when its turn comes and the pack is still full
    seed_goods(game, personal={'stone': 100})
    with freeze_time(game['start'] + timedelta(hours=2)):
        wheat = act(game, 'queue_job', kind='craft', item='stone_block', quantity=1, source='tribe')['jobs'][-1]
        waiting = act(game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'])['jobs'][-1]
        assert waiting['status'] == 'queued'
    with freeze_time(game['start'] + timedelta(hours=4)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        job = next(job for job in state['jobs'] if job['id'] == waiting['id'])
        assert (job['status'], job['stopped'], job['completed']) == ('completed', 'pack_full', 0)
        assert job['end_at'] == job['start_at'] == wheat['end_at']


def test_goods_set_aside_or_listed_from_the_pack_still_take_its_room(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'timber')
    seed_goods(game, personal={'stone': 95})
    with freeze_time(game['start']):
        # 40 stone are listed for sale and still take up the pack until they are sold
        act(game, 'create_listing', kind='sell', item='stone', quantity=40, price=1, account='personal')
        act(game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'])
    with freeze_time(game['start'] + timedelta(hours=1)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert state['viewer']['inventory']['timber'] == 5
        assert state['jobs'][-1]['stopped'] == 'pack_full'
        assert parse_datetime(state['jobs'][-1]['end_at']) == game['start'] + timedelta(minutes=30)


# Crafting


def test_every_recipe_for_goods_never_expands_its_store_even_with_byproducts():
    """Finished goods and any simultaneous byproduct fit into the room their inputs reserved."""
    assert set(CRAFTED) == set(RECIPES) - set(PLACED)
    assert set(CRAFTED) & LEGACY_RECIPES == {
        'lumber',
        'iron_ingot',
        'leather',
        'stone_block',
        'pickaxe',
        'axe',
        'bread',
        'smoked_fish',
    }
    assert len(CRAFTED) == 43
    for item in CRAFTED:
        inputs = RECIPES[item]['inputs']
        # Barbed wire swaps one steel for one good; a fifth fuel also yields sulfur.
        byproduct = RECIPES[item].get('byproduct')
        outputs = 1 + (byproduct['amount'] if byproduct else 0)
        assert sum(inputs.values()) >= outputs, item
        if byproduct:
            assert byproduct['per'] > 0
            assert store_for(byproduct['item']) == store_for(item)
        # Food is only ever made of food and materials of materials, so the item goes back to the same store
        assert {store_for(used) for used in inputs} == {store_for(item)}, item
    # What is built on a tile is made of materials alone and takes no room in any store
    for item in PLACED:
        assert not set(RECIPES[item]['inputs']) & FOOD, item


def test_crafted_goods_go_back_to_where_their_materials_came_from_even_when_it_is_full(country_game):
    game = country_game
    furnace = facility(game, 'furnace')
    capital = fresh(game).state['tribes'][0]['capital_id']
    with freeze_time(game['start']):
        state = services.get_state(game['alice'], game['tournament'].pk)
        room = own(state)['storage']['materials']
        # The warehouse is full to the last space, and so is the pack
        seed_goods(
            game,
            inventory={'iron_ore': 20, 'coal': 10, 'stone': room['capacity'] - room['used'] - 30},
            personal={'wheat': 8, 'stone': 92},
        )
        state = act(game, 'queue_job', kind='craft', item='iron_ingot', quantity=10)
        ingots = state['jobs'][-1]
        assert own(state)['storage']['materials']['used'] == room['capacity']
        # Furnace work is worked at the furnace. Its materials came from the country's stores, so it goes back there.
        assert (ingots['source'], ingots['destination'], ingots['facility_id']) == ('tribe', 'tribe', furnace)
        assert ingots['plot_id'] == land(game)['id']
        state = act(game, 'queue_job', kind='craft', item='bread', quantity=2, source='personal', destination='tribe')
        bread = state['jobs'][-1]
        # Bread is made by hand, nowhere in particular, and goes back to the pack its wheat left
        assert (bread['source'], bread['destination'], bread['plot_id']) == ('personal', 'personal', None)
        assert 'facility_id' not in bread
        assert state['viewer']['storage']['used'] == 100
        assert capital != ingots['plot_id']
    with freeze_time(game['start'] + timedelta(minutes=9)):
        # Each item arrives as it is finished and takes the place of what it used
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert own(state)['inventory']['iron_ingot'] == 3
        assert own(state)['storage']['materials']['used'] == room['capacity'] - 6
    with freeze_time(game['start'] + timedelta(hours=1)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert own(state)['inventory']['iron_ingot'] == 10
        assert own(state)['storage']['materials']['used'] == room['capacity'] - 20
        # The meals are the citizen's own. In a pack they feed no one.
        assert state['viewer']['inventory']['bread'] == 2
        assert state['viewer']['storage']['used'] == 94
        assert own(state)['inventory']['bread'] == own(state)['food']
        assert not Activity.objects.filter(tournament=game['tournament'], text__contains='lost').exists()


def test_work_that_lacks_materials_names_the_place_that_is_short(country_game):
    game = country_game
    with freeze_time(game['start']):
        seed_goods(game, inventory={'timber': 0, 'wheat': 0}, personal={'timber': 0, 'wheat': 0})
        # The country keeps food in its food store and everything else in its warehouse
        for item, source, short in (
            ('lumber', 'tribe', 'timber in the warehouse'),
            ('bread', 'tribe', 'wheat in the food store'),
            ('lumber', 'personal', 'timber in your pack'),
        ):
            with pytest.raises(ValidationError, match=f'Not enough {short}'):
                act(game, 'queue_job', kind='craft', item=item, quantity=1, source=source)


def test_tools_belong_to_whoever_owned_what_they_were_made_from(country_game):
    game = country_game
    citizen = add_citizen(game, 'toolmaker')
    workshop = facility(game, 'workshop')
    seed_goods(game, inventory={'iron_ingot': 2, 'lumber': 2})
    tournament = fresh(game)
    tournament.state['players'][str(citizen.pk)]['inventory'] = {'iron_ingot': 2, 'lumber': 2}
    tournament.save(update_fields=['state'])
    with freeze_time(game['start']):
        mine = act(game, 'queue_job', user=citizen, kind='craft', item='axe', source='personal')['jobs'][-1]
        shared = act(game, 'queue_job', kind='craft', item='axe')['jobs'][-1]
        # Any number of citizens work at the workshop at once, each in their own queue
        assert mine['facility_id'] == shared['facility_id'] == workshop
        assert mine['start_at'] == shared['start_at']
    with freeze_time(game['start'] + timedelta(minutes=30)):
        state = services.get_state(citizen, game['tournament'].pk)
        assert state['viewer']['inventory']['axe'] == 1
        assert own(state)['inventory']['axe'] == 1


def test_cancelled_crafting_keeps_what_it_made_and_returns_the_rest(country_game):
    game = country_game
    seed_goods(game, personal={'timber': 20})
    with freeze_time(game['start']):
        job = act(game, 'queue_job', kind='craft', item='lumber', quantity=10, source='personal')['jobs'][-1]
    with freeze_time(game['start'] + timedelta(minutes=7)):
        state = act(game, 'cancel_job', job_id=job['id'])
        assert state['viewer']['inventory']['lumber'] == 3
        assert state['viewer']['inventory']['timber'] == 14
        assert state['viewer']['storage']['used'] == 17
        assert own(state)['inventory'].get('lumber', 0) == 0


def test_facility_work_needs_the_finished_building_and_keeps_it_standing(country_game):
    game = country_game
    citizen = add_citizen(game, 'smith')
    seed_goods(game, inventory={'iron_ore': 40, 'coal': 20, 'timber': 40, 'stone': 40})
    plot = land(game)
    with freeze_time(game['start']):
        with pytest.raises(ValidationError, match='finished furnace'):
            act(game, 'queue_job', kind='craft', item='iron_ingot', quantity=1)
        state, built = build(game, 'furnace', plot, 6, 6)
        # A furnace that is still going up is not there yet
        with pytest.raises(ValidationError, match='finished furnace'):
            act(game, 'queue_job', user=citizen, kind='craft', item='iron_ingot', quantity=1)
        finish_now(game, state)
        furnace = built['building_id']
        job = act(game, 'queue_job', user=citizen, kind='craft', item='iron_ingot', quantity=10)['jobs'][-1]
        assert (job['facility_id'], job['plot_id']) == (furnace, plot['id'])
        with pytest.raises(ValidationError, match='Work is queued or running at the furnace'):
            act(game, 'demolish_building', plot_id=plot['id'], building_id=furnace)
        # Upgrading the furnace does not interrupt the work there, and more can be queued meanwhile
        upgrade = act(game, 'queue_job', kind='upgrade', plot_id=plot['id'], building_id=furnace)['jobs'][-1]
        act(game, 'queue_job', user=citizen, kind='craft', item='iron_ingot', quantity=1)
    with freeze_time(game['start'] + timedelta(minutes=30)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert own(state)['inventory']['iron_ingot'] == 10
        assert own(state)['sites']['furnace']['status'] == 'upgrading'
        assert next(job for job in state['jobs'] if job['id'] == upgrade['id'])['status'] == 'working'
        with pytest.raises(ValidationError, match='finished and not listed'):
            act(game, 'demolish_building', plot_id=plot['id'], building_id=furnace)
    with freeze_time(game['start'] + timedelta(hours=2)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert own(state)['sites']['furnace']['level'] == 2
        assert own(state)['inventory']['iron_ingot'] == 11
        # With no work left there the leader may take it down
        state = act(game, 'demolish_building', plot_id=plot['id'], building_id=furnace)
        assert own(state)['sites']['furnace'] is None


def test_goods_are_crafted_and_what_stands_on_a_tile_is_built(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 40, 'stone': 40, 'lumber': 20, 'leather': 4, 'stone_block': 10})
    plot = land(game)
    with freeze_time(game['start']):
        for item in ('farm', 'barricade', 'stone_wall', 'scorpion'):
            with pytest.raises(ValidationError, match='Choose build for a building, defense or weapon'):
                act(game, 'queue_job', kind='craft', item=item, plot_id=plot['id'], tile_x=0, tile_y=0)
        with pytest.raises(ValidationError, match='Choose build for a building, defense or weapon'):
            act(game, 'queue_job', kind='build', item='lumber', plot_id=plot['id'], tile_x=0, tile_y=0)
        with pytest.raises(ValidationError, match='one building, defense or weapon at a time'):
            act(game, 'queue_job', kind='build', item='barricade', quantity=2, plot_id=plot['id'], tile_x=0, tile_y=0)


# Production buildings


def production(game, plan):
    """Stand finished production buildings holding the given output on US plots whose ground holds what they make,
    as {building id: (plot id, item)}."""
    tournament = fresh(game)
    sea = next(p for p in tournament.state['plots'] if p['tribe_id'] is None and p['terrain'] == 'sea')
    sea['tribe_id'] = 1
    made = {}
    for item, stored in plan:
        plot = next(
            p
            for p in tournament.state['plots']
            if p['tribe_id'] == 1
            and (p['id'], item) not in made.values()
            and world.supply(tournament, p, BUILDINGS[item]['resource'])
        )
        row, _ = PlotState.objects.get_or_create(tournament=tournament, plot_id=plot['id'])
        entity = services._entity(tournament.state, item, *site(tournament, plot, item, row), status='ready')
        entity['stored'] = stored
        row.buildings.append(entity)
        row.save()
        made[entity['id']] = (plot['id'], item)
    tournament.save(update_fields=['state'])
    return made


def test_collect_from_all_buildings_takes_the_fullest_first_and_leaves_what_does_not_fit(country_game):
    game = country_game
    made = production(game, [('lumber_camp', 100), ('quarry', 40), ('farm', 30), ('dock', 20), ('hunting_lodge', 0)])
    with freeze_time(game['start']):
        state = services.get_state(game['alice'], game['tournament'].pk)
        output = {row['id']: row for row in own(state)['output']}
        assert {
            tuple(row[key] for key in ('item', 'resource', 'store', 'stored', 'capacity')) for row in output.values()
        } == {
            ('lumber_camp', 'timber', 'warehouse', 100, 100),
            ('quarry', 'stone', 'warehouse', 40, 100),
            ('farm', 'wheat', 'food_store', 30, 100),
            ('dock', 'fish', 'food_store', 20, 100),
            ('hunting_lodge', 'animal_hide', 'warehouse', 0, 100),
        }
        assert {row['plot_id'] for row in output.values()} == {plot for plot, _ in made.values()}
        # The warehouse has 50 spaces left: the full lumber camp goes first and the stone stays where it is
        room = own(state)['storage']['materials']
        seed_goods(game, inventory={'coal': room['capacity'] - room['used'] - 50})
        state = act(game, 'collect_all', store='warehouse')
        # The answer says what moved, what stayed behind and why
        assert state['notice'] == (
            'Collected 50 timber into the warehouse. 50 timber and 40 stone stayed in the buildings: the warehouse is full.'
        )
        assert own(state)['inventory']['timber'] == 50 and own(state)['inventory'].get('stone', 0) == 0
        assert own(state)['storage']['materials']['used'] == room['capacity']
        waiting = {row['item']: row['stored'] for row in own(state)['output']}
        assert waiting == {'lumber_camp': 50, 'quarry': 40, 'farm': 30, 'dock': 20, 'hunting_lodge': 0}
        # The food store takes what farms and docks hold, and nothing else
        state = act(game, 'collect_all', store='food_store')
        assert state['notice'] == 'Collected 30 wheat and 20 fish into the food store.'
        assert (own(state)['inventory']['wheat'], own(state)['inventory']['fish']) == (30, 20)
        waiting = {row['item']: row['stored'] for row in own(state)['output']}
        assert waiting == {'lumber_camp': 50, 'quarry': 40, 'farm': 0, 'dock': 0, 'hunting_lodge': 0}
        # Collected goods go to the country's stores and never to a pack
        assert state['viewer']['storage']['used'] == 0
        # A full store takes nothing, and says so
        state = act(game, 'collect_all', store='warehouse')
        assert state['notice'] == (
            'Nothing was collected: the warehouse is full. 50 timber and 40 stone stayed in the buildings.'
        )
        assert own(state)['inventory']['timber'] == 50
        # A plain reading of the game carries no answer to an action
        assert 'notice' not in services.get_state(game['alice'], game['tournament'].pk)
        with pytest.raises(ValidationError, match='No building has anything waiting for the food store'):
            act(game, 'collect_all', store='food_store')
        with pytest.raises(ValidationError):
            act(game, 'collect_all', store='pack')
    texts = list(
        Activity.objects.filter(tournament=game['tournament'], tribe_id=1, topic='work')
        .order_by('pk')
        .values_list('text', flat=True)
    )[-3:]
    assert texts == [
        (
            'collected 50 timber from a building into the warehouse. '
            '50 timber and 40 stone stayed in the buildings: the warehouse is full.'
        ),
        'collected 30 wheat and 20 fish from 2 buildings into the food store.',
        'found no room in the warehouse for the 50 timber and 40 stone waiting in its buildings.',
    ]


def test_collect_everything_fills_both_stores_in_one_go_and_names_the_one_that_ran_out_of_room(country_game):
    game = country_game
    production(game, [('lumber_camp', 100), ('quarry', 40), ('farm', 30), ('dock', 20)])
    with freeze_time(game['start']):
        state = services.get_state(game['alice'], game['tournament'].pk)
        room = own(state)['storage']['materials']
        seed_goods(game, inventory={'coal': room['capacity'] - room['used'] - 50})
        # No store named: every building is collected from, each into the store it feeds
        state = act(game, 'collect_all')
        assert state['notice'] == (
            'Collected 50 timber, 30 wheat and 20 fish into the warehouse and the food store. '
            '50 timber and 40 stone stayed in the buildings: the warehouse is full.'
        )
        assert (own(state)['inventory']['wheat'], own(state)['inventory']['fish']) == (30, 20)
        waiting = {row['item']: row['stored'] for row in own(state)['output']}
        assert waiting == {'lumber_camp': 50, 'quarry': 40, 'farm': 0, 'dock': 0}
        # Only the warehouse's buildings still hold anything, and it has no room
        state = act(game, 'collect_all')
        assert state['notice'] == (
            'Nothing was collected: the warehouse is full. 50 timber and 40 stone stayed in the buildings.'
        )
        seed_goods(game, inventory={'coal': 0})
        state = act(game, 'collect_all')
        assert state['notice'] == 'Collected 50 timber and 40 stone into the warehouse.'
        with pytest.raises(ValidationError, match='No building has anything waiting to be collected'):
            act(game, 'collect_all')
    texts = list(
        Activity.objects.filter(tournament=game['tournament'], tribe_id=1, topic='work')
        .order_by('pk')
        .values_list('text', flat=True)
    )[-3:]
    assert texts == [
        (
            'collected 50 timber, 30 wheat and 20 fish from 3 buildings into the warehouse and the food store. '
            '50 timber and 40 stone stayed in the buildings: the warehouse is full.'
        ),
        'found no room in the warehouse for the 50 timber and 40 stone waiting in their buildings.',
        'collected 50 timber and 40 stone from 2 buildings into the warehouse.',
    ]


def test_collect_resource_limits_the_total_across_plots_and_retries_only_once(country_game):
    game = country_game
    made = production(game, [('iron_mine', 60), ('iron_mine', 80), ('quarry', 100), ('farm', 35)])
    first, second, quarry, farm = made
    assert made[first][0] != made[second][0]
    with freeze_time(game['start']):
        room = own(services.get_state(game['alice'], game['tournament'].pk))['storage']['materials']
        seed_goods(game, inventory={'coal': room['capacity'] - room['used'] - 212})
        request_id = uuid4()
        state = act(game, 'collect_resource', item='iron_ore', quantity=100, request_id=request_id)
        assert state['notice'] == 'Collected 100 iron ore into the warehouse.'
        # The fuller mine goes first even though the quarry is fuller still.
        retry = act(game, 'collect_resource', item='iron_ore', quantity=100, request_id=request_id)
        for result in (state, retry):
            country = own(result)
            assert country['inventory']['iron_ore'] == 100
            assert country['storage']['materials']['used'] == room['capacity'] - 112
            assert {row['id']: row['stored'] for row in country['output']} == {
                first: 40,
                second: 0,
                quarry: 100,
                farm: 35,
            }
        assert (
            Activity.objects.filter(
                tournament=game['tournament'],
                topic='work',
                text='collected 100 iron ore from 2 buildings into the warehouse.',
            ).count()
            == 1
        )
        # Another citizen may have collected some of the amount shown on the page.
        state = act(game, 'collect_resource', item='iron_ore', quantity=100)
        assert state['notice'] == 'Collected 40 iron ore into the warehouse.'
        assert own(state)['inventory']['iron_ore'] == 140
        with pytest.raises(ValidationError, match='No building has iron ore'):
            act(game, 'collect_resource', item='iron_ore')


def test_collect_resource_respects_capacity_and_can_collect_all_of_one_food(country_game):
    game = country_game
    production(game, [('lumber_camp', 70), ('quarry', 100), ('farm', 10), ('farm', 30), ('dock', 60)])
    with freeze_time(game['start']):
        room = own(services.get_state(game['alice'], game['tournament'].pk))['storage']['materials']
        seed_goods(game, inventory={'coal': room['capacity'] - room['used'] - 20})
        state = act(game, 'collect_resource', item='timber', quantity=50)
        assert state['notice'] == (
            'Collected 20 timber into the warehouse. 50 timber stayed in the buildings: the warehouse is full.'
        )
        state = act(game, 'collect_resource', item='timber')
        assert state['notice'] == 'Nothing was collected: the warehouse is full. 50 timber stayed in the buildings.'
        state = act(game, 'collect_resource', item='wheat')
        assert state['notice'] == 'Collected 40 wheat into the food store.'
        assert own(state)['inventory']['wheat'] == 40
        assert own(state)['inventory']['timber'] == 20
        assert state['viewer']['storage']['used'] == 0
        assert {row['item']: row['stored'] for row in own(state)['output']} == {
            'lumber_camp': 50,
            'quarry': 100,
            'farm': 0,
            'dock': 60,
        }


def test_collect_resource_rejects_invalid_requests_and_cannot_take_from_another_country(country_game):
    game = country_game
    production(game, [('quarry', 40)])
    with freeze_time(game['start']):
        for data in ({}, {'item': 'quarry'}, {'item': 'lumber'}, {'item': None}):
            with pytest.raises(ValidationError, match='Choose a valid item'):
                act(game, 'collect_resource', **data)
        for quantity in (0, -1, 1.5, True, '2', None, services.MAX_AMOUNT + 1):
            with pytest.raises(ValidationError, match='quantity must be a whole number'):
                act(game, 'collect_resource', item='stone', quantity=quantity)
        with pytest.raises(ValidationError, match='No building has stone'):
            act(game, 'collect_resource', item='stone', user=game['bob'])
        state = act(game, 'collect_resource', item='stone', quantity=1)
        assert state['notice'] == 'Collected 1 stone into the warehouse.'
        assert own(state)['output'][0]['stored'] == 39


def test_a_full_building_stops_and_a_single_collection_says_what_stayed(country_game):
    game = country_game
    made = production(game, [('lumber_camp', 99)])
    [(building_id, (plot_id, _))] = made.items()
    with freeze_time(game['start'] + timedelta(hours=10)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        [row] = own(state)['output']
        # It filled and stopped, and nothing it made was lost or spilled
        assert (row['stored'], row['capacity']) == (100, 100)
        assert own(state)['inventory'].get('timber', 0) == 0
        room = own(state)['storage']['materials']
        seed_goods(game, inventory={'coal': room['capacity'] - room['used'] - 30})
        state = act(game, 'collect_building', plot_id=plot_id, building_id=building_id)
        assert state['notice'] == (
            'Collected 30 timber into the warehouse. 70 timber stayed in the lumber camp: the warehouse is full.'
        )
        assert own(state)['inventory']['timber'] == 30
        assert own(state)['output'][0]['stored'] == 70
        assert state['viewer']['storage']['used'] == 0
    plot = next(p for p in fresh(game).state['plots'] if p['id'] == plot_id)
    assert Activity.objects.filter(
        tournament=game['tournament'],
        text=f'collected 30 timber from the lumber camp on {services.wording.plot_name(plot)}. '
        'The rest did not fit in the warehouse.',
    ).exists()


# Weapons and defenses


def test_weapons_and_defenses_are_built_on_their_tile_by_any_citizen_and_belong_to_the_country(country_game):
    game = country_game
    citizen = add_citizen(game, 'engineer')
    seed_goods(game, inventory={'lumber': 9, 'leather': 2})
    tournament = fresh(game)
    tournament.state['players'][str(citizen.pk)]['inventory'] = {'lumber': 5}
    tournament.save(update_fields=['state'])
    plot = land(game)
    with freeze_time(game['start']):
        state, weapon = build(game, 'scorpion', plot, 0, 0, user=citizen)
        state, wall = build(game, 'barricade', plot, 4, 0, user=citizen, source='personal')
        # Each is a construction site on its own tiles from the moment it is queued
        raised = services.get_plot(game['alice'], game['tournament'].pk, plot['id'])['buildings']
        assert [(e['item'], e['x'], e['y'], e['status']) for e in raised] == [
            ('scorpion', 0, 0, 'constructing'),
            ('barricade', 4, 0, 'constructing'),
        ]
        assert state['units'] == []
        assert (weapon['kind'], weapon['plot_id'], weapon['destination']) == ('build', plot['id'], None)
        assert state['viewer']['inventory']['lumber'] == 0 and own(state)['inventory']['lumber'] == 5
        with pytest.raises(ValidationError, match='occupied'):
            build(game, 'farm', plot, 1, 1)
        # Their work can be bought like a building's: the weapon takes twenty minutes, and the wall waits behind it
        assert (weapon['speed_up_price'], wall['speed_up_price']) == (20, 60)
        # Cancelling gives the materials back to where they came from and frees the tiles
        state = act(game, 'cancel_job', user=citizen, job_id=wall['id'])
        assert state['viewer']['inventory']['lumber'] == 5
        state, wall = build(game, 'barricade', plot, 4, 0, user=citizen, source='personal')
    with freeze_time(game['start'] + timedelta(hours=1)):
        state = act(game, 'remove_member', user_id=citizen.pk)
        # Both stand where they were built and stay with the country when their builder has gone
        units = {unit['item']: unit for unit in state['units']}
        assert (units['scorpion']['plot_id'], units['scorpion']['x'], units['scorpion']['y']) == (plot['id'], 0, 0)
        assert (units['barricade']['plot_id'], units['barricade']['x'], units['barricade']['y']) == (plot['id'], 4, 0)
        assert all(unit['tribe_id'] == 1 and unit['controller_id'] == game['alice'].pk for unit in units.values())
        assert 'target_id' not in units['scorpion']
    assert 'armory' not in fresh(game).state


def test_tnb_finishes_a_weapon_or_a_defense_at_once_like_a_building(country_game):
    game = country_game
    citizen = add_citizen(game, 'engineer')
    seed_goods(game, inventory={'lumber': 9, 'leather': 2})
    plot = land(game)
    with freeze_time(game['start']):
        act(game, 'treasury_deposit', amount=100)
        state, weapon = build(game, 'scorpion', plot, 0, 0, user=citizen)
        state, wall = build(game, 'barricade', plot, 4, 0, user=citizen)
        gather = act(game, 'queue_job', kind='gather', item='wheat', hours=1, plot_id=plot['id'])['jobs'][-1]
    with freeze_time(game['start'] + timedelta(minutes=5)):
        # Gathering runs its time: only what is built on the map can be bought
        assert 'speed_up_price' not in gather
        with pytest.raises(ValidationError, match='Only construction on the map'):
            act(game, 'speed_up', job_id=gather['id'])
        # The barricade still waits behind the scorpion, so its price covers that wait. Any citizen may pay, here
        # the leader from the treasury, and never more than the price they were shown.
        with pytest.raises(ValidationError, match='costs 55 TNB, more than the 54 TNB you agreed to'):
            act(game, 'speed_up', job_id=wall['id'], account='tribe', max_price=54)
        state = act(game, 'speed_up', job_id=wall['id'], account='tribe', max_price=55)
        assert own(state)['treasury'] == 45
        units = {unit['item']: unit for unit in state['units']}
        assert (units['barricade']['plot_id'], units['barricade']['x'], units['barricade']['y']) == (plot['id'], 4, 0)
        assert 'scorpion' not in units
        state = act(game, 'speed_up', job_id=weapon['id'], max_price=15)
        assert state['viewer']['wallet_balance'] == 885
        assert {unit['item'] for unit in state['units']} == {'barricade', 'scorpion'}
        done = {job['id']: job for job in state['jobs']}
        for job in (weapon, wall):
            assert done[job['id']]['status'] == 'completed'
            assert 'speed_up_price' not in done[job['id']]
        raised = services.get_plot(game['alice'], game['tournament'].pk, plot['id'])['buildings']
        assert [(e['item'], e['status']) for e in raised] == [('scorpion', 'ready'), ('barricade', 'ready')]
        with pytest.raises(ValidationError, match='already finished'):
            act(game, 'speed_up', job_id=weapon['id'])
    assert fresh(game).system_revenue == 70
    assert Activity.objects.filter(
        tournament=game['tournament'],
        text=f'paid 55 TNB from the treasury to finish a barricade on {services.wording.plot_name(plot)} at once.',
    ).exists()
    verify_accounting(fresh(game))


def test_a_workshop_weapon_needs_the_workshop_and_stands_on_its_own_tile(country_game):
    game = country_game
    seed_goods(game, inventory={'lumber': 20, 'iron_ingot': 10})
    plot = land(game)
    with freeze_time(game['start']):
        with pytest.raises(ValidationError, match='finished workshop'):
            build(game, 'catapult', plot, 0, 0)
        workshop = facility(game, 'workshop')
        _state, job = build(game, 'catapult', plot, 0, 0)
        assert job['plot_id'] == plot['id'] and 'facility_id' not in job
        # Building it is no work at the workshop, so the workshop is free to go
        act(game, 'demolish_building', plot_id=plot['id'], building_id=workshop)
    with freeze_time(game['start'] + timedelta(hours=2)):
        [unit] = services.get_state(game['alice'], game['tournament'].pk)['units']
        assert (unit['item'], unit['x'], unit['y']) == ('catapult', 0, 0)


def test_a_defense_never_moves_or_sells_and_retains_its_own_health(country_game):
    game = country_game
    seed_goods(game, inventory={'lumber': 10})
    capital = next(p for p in fresh(game).state['plots'] if p['id'] == fresh(game).state['tribes'][0]['capital_id'])
    with freeze_time(game['start']):
        build(game, 'barricade', land(game), 15, 15)
        build(game, 'barricade', capital, 15, 15)
    with freeze_time(game['start'] + timedelta(hours=2)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        first, second = state['units']
        assert first['health'] == second['health'] == DEFENSES['barricade']
        assert not first['targetable'] and not second['targetable']
        with pytest.raises(ValidationError, match='stays where it was built'):
            act(game, 'deploy', unit_id=first['id'], plot_id=capital['id'], tile_x=0, tile_y=15)
        with pytest.raises(ValidationError):
            act(
                game,
                'create_listing',
                kind='sell',
                item='barricade',
                quantity=1,
                price=5,
                account='tribe',
                unit_id=first['id'],
            )
        assert 'barricade' not in catalog()['market_items'] and set(DEFENSES).isdisjoint(catalog()['market_items'])
        assert set(UNITS) <= set(catalog()['market_items'])
        # Only the leader takes one down
        citizen = add_citizen(game, 'sapper')
        with pytest.raises(PermissionDenied, match='leader'):
            act(game, 'demolish_building', user=citizen, plot_id=first['plot_id'], building_id=first['id'])
    with freeze_time(game['tournament'].ends_at):
        battle = services.get_state(game['alice'], game['tournament'].pk)['battle']
        # Defenses protect their own plots; merely building them never changes the score.
        assert all(row['score'] == 0 for row in battle['standings'])
        assert battle['attacks'] == []


def border(game):
    """Give India the plot next to a US land plot, and answer (the US plot, a US land plot out of a scorpion's reach)."""
    tournament = fresh(game)
    plot = land(game)
    fields = [p for p in tournament.state['plots'] if p['tribe_id'] == 1 and p['terrain'] == 'land']
    neighbour = next(p for p in tournament.state['plots'] if p['tribe_id'] is None and services.distance(plot, p) == 1)
    neighbour['tribe_id'] = 2
    tournament.save(update_fields=['state'])
    far = max(fields, key=lambda p: (services.distance(p, neighbour), -p['id']))
    assert services.distance(far, neighbour) > UNITS['scorpion']['range']
    return plot, far


def test_only_the_leader_moves_and_sells_weapons_and_standing_aims_are_rejected(country_game):
    game = country_game
    citizen = add_citizen(game, 'gunner')
    seed_goods(game, inventory={'lumber': 4, 'leather': 2})
    plot, far = border(game)
    with freeze_time(game['start']):
        build(game, 'scorpion', plot, 0, 0, user=citizen)
    with freeze_time(game['start'] + timedelta(minutes=20)):
        [unit] = services.get_state(citizen, game['tournament'].pk)['units']
        assert 'target_id' not in unit and 'valid_target_ids' not in unit
        sale = {'kind': 'sell', 'item': 'scorpion', 'quantity': 1, 'price': 10, 'account': 'tribe'}
        with pytest.raises(PermissionDenied, match='leader'):
            act(game, 'deploy', user=citizen, unit_id=unit['id'], tile_x=6, tile_y=6)
        with pytest.raises(PermissionDenied, match='leader'):
            act(game, 'create_listing', user=citizen, unit_id=unit['id'], **sale)
        with pytest.raises(ValidationError, match='Standing aims'):
            act(game, 'deploy', unit_id=unit['id'], target_id=2)
        [moved] = act(game, 'deploy', unit_id=unit['id'], plot_id=plot['id'], tile_x=6, tile_y=6)['units']
        assert (moved['x'], moved['y']) == (6, 6)
        [moved] = act(game, 'deploy', unit_id=unit['id'], plot_id=far['id'], tile_x=6, tile_y=6)['units']
        assert moved['plot_id'] == far['id'] and moved['armed'] is True
        [moved] = act(game, 'deploy', unit_id=unit['id'], plot_id=plot['id'], tile_x=0, tile_y=0)['units']
        assert moved['plot_id'] == plot['id'] and 'target_id' not in moved
    with freeze_time(game['tournament'].ends_at):
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert state['attacks'] == []
        assert all(row['score'] == 0 for row in state['standings'])


def test_a_listed_weapon_stays_where_it_stands_and_does_not_fight_until_bought_or_withdrawn(country_game):
    game = country_game
    seed_goods(game, inventory={'lumber': 8, 'leather': 4})
    plot, _ = border(game)
    with freeze_time(game['start']):
        build(game, 'scorpion', plot, 0, 0)
        build(game, 'scorpion', plot, 4, 0)
    with freeze_time(game['start'] + timedelta(hours=1)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        kept, sold = state['units']
        sale = {'kind': 'sell', 'item': 'scorpion', 'quantity': 1, 'price': 7, 'account': 'tribe'}
        state = act(game, 'create_listing', unit_id=sold['id'], **sale)
        listing = next(offer for offer in state['listings'] if offer.get('unit_id') == sold['id'])
        listed = next(unit for unit in state['units'] if unit['id'] == sold['id'])
        # It is still on its tile, marked as listed, with no target
        assert (listed['plot_id'], listed['x'], listed['listing_id']) == (plot['id'], 4, listing['id'])
        assert 'target_id' not in listed
        for change in ({'target_id': 2}, {'tile_x': 8, 'tile_y': 8}):
            with pytest.raises(PermissionDenied, match='unlisted'):
                act(game, 'deploy', unit_id=sold['id'], **change)
        with pytest.raises(ValidationError, match='not listed'):
            act(game, 'demolish_building', plot_id=plot['id'], building_id=sold['id'])
        with pytest.raises(ValidationError, match='unlisted'):
            act(game, 'create_listing', unit_id=sold['id'], **sale)
        # Its ground stays taken
        with pytest.raises(ValidationError, match='occupied'):
            build(game, 'farm', plot, 4, 0)
        # Taken off the market it keeps its health and ammunition
        state = act(game, 'cancel_listing', listing_id=listing['id'])
        back = next(unit for unit in state['units'] if unit['id'] == sold['id'])
        assert 'listing_id' not in back and back['armed'] is True and back['health'] == 12
        state = act(game, 'create_listing', unit_id=sold['id'], **sale)
        listing = next(offer for offer in state['listings'] if offer.get('unit_id') == sold['id'])
    with freeze_time(game['tournament'].ends_at - timedelta(hours=1)):
        # The buyer's leader puts it on their own land, where it has no target
        act(game, 'treasury_deposit', user=game['bob'], amount=20)
        target = next(p for p in fresh(game).state['plots'] if p['tribe_id'] == 2 and p['terrain'] == 'land')
        buy = {'listing_id': listing['id'], 'quantity': 1, 'account': 'tribe', 'plot_id': target['id']}
        with pytest.raises(ValidationError, match='occupied'):
            town = own(services.get_state(game['bob'], game['tournament'].pk), 2)['sites']['warehouse']
            taken = {**buy, 'plot_id': town['plot_id'], 'tile_x': town['x'], 'tile_y': town['y']}
            act(game, 'fill_listing', user=game['bob'], **taken)
        state = act(game, 'fill_listing', user=game['bob'], **buy, tile_x=12, tile_y=12)
        bought = next(unit for unit in state['units'] if unit['id'] == sold['id'])
        assert (bought['tribe_id'], bought['plot_id'], bought['x']) == (2, target['id'], 12)
        assert bought['armed'] is True and bought['health'] == 12
        assert 'listing_id' not in bought
        tournament = fresh(game)
        assert (tournament.state['tribes'][0]['treasury'], tournament.state['tribes'][1]['treasury']) == (7, 13)
        verify_accounting(tournament)
        # An unsold scorpion stays on the market at the tournament cutoff
        state = act(game, 'create_listing', unit_id=kept['id'], **sale)
    with freeze_time(game['tournament'].ends_at):
        battle = services.get_state(game['alice'], game['tournament'].pk)['battle']
        assert battle['attacks'] == []


def test_a_new_elected_leader_controls_existing_weapons_without_a_final_battle(country_game):
    game = country_game
    successor = add_citizen(game, 'next_leader')
    seed_goods(game, inventory={'lumber': 4, 'leather': 2})
    plot, _ = border(game)
    with freeze_time(game['start']):
        build(game, 'scorpion', plot, 0, 0)
    with freeze_time(game['start'] + timedelta(minutes=20)):
        [unit] = services.get_state(game['alice'], game['tournament'].pk)['units']
        assert unit['controller_id'] == game['alice'].pk
        tournament = fresh(game)
        # Move the existing second election forward so there is no extra ballot at the end.
        tournament.state['tribes'][0]['elections'][1].update(
            {
                'id': 2,
                'opens_at': (game['start'] + timedelta(minutes=20)).isoformat(),
                'closes_at': (game['start'] + timedelta(minutes=30)).isoformat(),
                'closed': False,
                'winner_id': None,
                'votes': {str(game['alice'].pk): successor.pk, str(successor.pk): successor.pk},
            }
        )
        tournament.save(update_fields=['state'])
    with freeze_time(game['start'] + timedelta(minutes=30)):
        with pytest.raises(PermissionDenied, match='leader'):
            act(game, 'deploy', unit_id=unit['id'], tile_x=4, tile_y=4)
        act(game, 'deploy', user=successor, unit_id=unit['id'], tile_x=4, tile_y=4)
    with freeze_time(game['tournament'].ends_at):
        result = services.get_state(game['alice'], game['tournament'].pk)
        assert result['units'][0]['controller_id'] == successor.pk
        assert result['attacks'] == []
        assert all(row['score'] == 0 for row in result['standings'])
        with pytest.raises(ValidationError, match='ended'):
            act(game, 'vote', candidate_id=game['alice'].pk)
        assert services.get_state(game['alice'], game['tournament'].pk)['battle'] == result['battle']


# Saved data from before the silo became the food store


def test_saved_games_that_say_silo_are_renamed_to_the_food_store(country_game):
    from importlib import import_module

    from django.apps import apps
    from django.db import connection

    from thenewboston.notifications.models import Notification

    game = country_game
    tournament, alice = fresh(game), game['alice']
    plot = land(game)
    row, _ = PlotState.objects.get_or_create(tournament=tournament, plot_id=plot['id'])
    row.buildings = [
        {'id': 901, 'item': 'silo', 'x': 0, 'y': 0, 'size': 3, 'level': 2, 'status': 'ready', 'stored': 0},
        {'id': 902, 'item': 'farm', 'x': 4, 'y': 0, 'size': 3, 'level': 1, 'status': 'ready', 'stored': 7},
    ]
    row.save()
    tournament.state['jobs'] = [
        {'id': 903, 'kind': 'build', 'item': 'silo', 'status': 'completed', 'user_id': alice.pk, 'tribe_id': 1},
        {'id': 904, 'kind': 'upgrade', 'item': 'silo', 'status': 'working', 'user_id': alice.pk, 'tribe_id': 1},
        {'id': 905, 'kind': 'craft', 'item': 'bread', 'status': 'completed', 'user_id': alice.pk, 'tribe_id': 1},
    ]
    tournament.state['players'][str(alice.pk)]['production'] = {'silo': 2, 'bread': 5}
    tournament.save(update_fields=['state'])
    Activity.objects.filter(tournament=tournament).delete()
    old = [
        'queued a silo on Land (3, 4).',
        'moved 5 bread from the silo to their pack.',
        'cancelled 4 bread. The unused materials went back to the warehouse and the silo.',
        'Silo upgraded.',
        'built 2 silos.',
        'gathered 10 timber.',
    ]
    for text in old:
        Activity.objects.create(tournament=tournament, tribe_id=1, user=alice, text=text)
    reminder = Notification.objects.create(
        owner=alice,
        payload={'notification_type': 'TRIBES_QUEUE_EMPTY', 'last_job': {'kind': 'build', 'item': 'silo'}},
    )
    other = Notification.objects.create(
        owner=alice,
        payload={'notification_type': 'TRIBES_QUEUE_EMPTY', 'last_job': {'kind': 'build', 'item': 'farm'}},
    )

    rename = import_module('thenewboston.tribes.migrations.0014_rename_silo_to_food_store').rename
    for _ in range(2):  # a second run finds nothing left to rename
        rename(apps, connection.schema_editor())
        tournament = fresh(game)
        row.refresh_from_db()
        assert [entity['item'] for entity in row.buildings] == ['food_store', 'farm']
        assert row.buildings[0]['level'] == 2 and row.buildings[1]['stored'] == 7
        assert [job['item'] for job in tournament.state['jobs']] == ['food_store', 'food_store', 'bread']
        assert tournament.state['players'][str(alice.pk)]['production'] == {'food_store': 2, 'bread': 5}
        assert list(Activity.objects.filter(tournament=tournament).order_by('pk').values_list('text', flat=True)) == [
            'queued a food store on Land (3, 4).',
            'moved 5 bread from the food store to their pack.',
            'cancelled 4 bread. The unused materials went back to the warehouse and the food store.',
            'Food store upgraded.',
            'built 2 food stores.',
            'gathered 10 timber.',
        ]
        reminder.refresh_from_db()
        other.refresh_from_db()
        assert reminder.payload['last_job'] == {'kind': 'build', 'item': 'food_store'}
        assert other.payload['last_job'] == {'kind': 'build', 'item': 'farm'}
