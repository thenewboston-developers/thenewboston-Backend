"""Where things stand decides what they make.

A plot's ground lies in natural stretches, and a production building works the tiles of its own ground within a tile
of its walls. A wagon yard brings in what the production buildings near it make. A furnace, workshop or plant keeps
making one of its goods out of the warehouse by itself.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from freezegun import freeze_time
from rest_framework.exceptions import PermissionDenied, ValidationError

from thenewboston.tribes import services, world
from thenewboston.tribes.countries import COUNTRIES, world_plots
from thenewboston.tribes.models import Activity, PlotState
from thenewboston.tribes.rules import BUILDINGS, FINITE, RECIPES, TILE_SIZE, TILE_YIELD, haul_reach, work_area

from .test_country_economy import act, fresh, legacy_ground, resource_plot, seed_goods, site
from .test_places import own

MAKER = {row['resource']: name for name, row in BUILDINGS.items() if row['resource']}
NEIGHBOURS = ((1, 0), (-1, 0), (0, 1), (0, -1))


def world_of(seed, geography=2):
    plots = world_plots([])
    return SimpleNamespace(state={'world_seed': seed, 'resource_geography': geography, 'tribes': [], 'plots': plots})


def stretches(grid, resource):
    """How many separate pieces a resource's ground lies in."""
    seen, pieces = set(), 0
    for start in (i for i in range(len(grid)) if grid[i] == resource):
        if start in seen:
            continue
        pieces += 1
        seen.add(start)
        stack = [start]
        while stack:
            x, y = stack[-1] % TILE_SIZE, stack.pop() // TILE_SIZE
            for dx, dy in NEIGHBOURS:
                index = (y + dy) * TILE_SIZE + x + dx
                if 0 <= x + dx < TILE_SIZE and 0 <= y + dy < TILE_SIZE and grid[index] == resource:
                    if index not in seen:
                        seen.add(index)
                        stack.append(index)
    return pieces


def stand(game, plot, item, x, y, **fields):
    """Arrange something finished on a plot without spending the test's clock building it."""
    tournament = fresh(game)
    row, _ = PlotState.objects.get_or_create(tournament=tournament, plot_id=plot['id'])
    entity = services._entity(tournament.state, item, x, y, status='ready')
    entity.update(fields)
    row.buildings.append(entity)
    row.save()
    tournament.save(update_fields=['state'])
    return entity['id']


def building(game, plot, building_id, *, user=None, at=None):
    with freeze_time(at or game['start']):
        detail = services.get_plot(user or game['alice'], game['tournament'].pk, plot['id'])
    return next(entry for entry in detail['buildings'] if entry['id'] == building_id)


def near(tournament, plot, item, around, gap):
    """A free corner for something that is to stand with `gap` tiles or fewer between its walls and a building's."""
    row = PlotState.objects.get(tournament=tournament, plot_id=plot['id'])
    size = world.footprint(item)
    for y in range(TILE_SIZE):
        for x in range(TILE_SIZE):
            apart = max(
                x - around['x'] - around['size'],
                around['x'] - x - size,
                y - around['y'] - around['size'],
                around['y'] - y - size,
            )
            if not 0 <= apart <= gap:
                continue
            try:
                world.validate_placement(tournament, plot, item, x, y, row)
            except ValidationError:
                continue
            return x, y
    raise AssertionError(f'No room for {item} near the building')


def camp(game, stored=0):
    """A finished lumber camp on forest, as (plot, its entity)."""
    plot, tile = resource_plot(game, 'timber')
    camp_id = stand(game, plot, 'lumber_camp', tile['x'], tile['y'], stored=stored)
    return plot, building(game, plot, camp_id)


# The ground


def test_new_ground_lies_in_one_stretch_for_each_resource_and_holds_what_the_patches_drew():
    for seed in ('first', 'second'):
        natural, squares = world_of(seed), world_of(seed, 1)
        for plot in natural.state['plots'][::7]:
            tiles, supplies = world.layout(natural, plot)
            # The plot holds exactly what it held when its ground lay in square patches
            assert supplies == world.layout(squares, plot)[1]
            grid = world.ground(natural, plot)
            assert len(tiles) == len(grid) == TILE_SIZE * TILE_SIZE
            assert set(grid) == set(supplies)
            assert all(stretches(grid, resource) == 1 for resource in supplies)
            assert world.resources(natural, plot) == {resource: grid.count(resource) for resource in supplies}


def test_every_resource_has_room_for_its_building_and_the_homestead_stays_whole():
    tournament = world_of('rooms')
    empty = SimpleNamespace(buildings=[])
    for plot in tournament.state['plots'][::5]:
        grid = world.ground(tournament, plot)
        for resource in set(grid):
            assert site(tournament, plot, MAKER[resource], empty), (plot['id'], resource)
        if plot['terrain'] == 'sea':
            continue
        template = COUNTRIES.get(plot['country_code']) or {'food': 'wheat'}
        food = 'wheat' if template['food'] == 'wheat' else 'animal_hide'
        cells = 2 if template.get('starting_size') == 1 else 1
        assert all(grid[y * TILE_SIZE + x] == food for y in range(cells * 4) for x in range(cells * 4))
        # Minerals never creep onto open ground, so a cell of it can still be built on all over
        drawn = {(cx, cy): resource for cx, cy, resource, _, _ in world.patches(tournament, plot)}
        open_ground = [cell for cell in drawn if all(found not in FINITE for found in grid_cell(grid, cell))]
        assert len(open_ground) >= sum(resource not in FINITE for resource in drawn.values())


def grid_cell(grid, cell):
    return [grid[(cell[1] * 4 + dy) * TILE_SIZE + cell[0] * 4 + dx] for dy in range(4) for dx in range(4)]


def test_a_tournament_that_began_before_keeps_its_square_patches():
    tournament = world_of('squares', 1)
    for plot in tournament.state['plots'][::9]:
        grid = world.ground(tournament, plot)
        for cx, cy, resource, _, _ in world.patches(tournament, plot):
            assert set(grid_cell(grid, (cx, cy))) == {resource}
        assert all(count % 16 == 0 for count in world.resources(tournament, plot).values())


def test_only_new_tournaments_lie_in_natural_stretches(country_game):
    assert world.natural(fresh(country_game))
    assert not world.natural(world_of('old', 1))
    assert not world.natural(SimpleNamespace(state={}))


# What a production building works


@pytest.fixture
def forest(monkeypatch):
    """A plot that is forest as far as its twelfth column and rock beyond it."""
    grid = tuple('timber' if x < 12 else 'stone' for _ in range(TILE_SIZE) for x in range(TILE_SIZE))
    monkeypatch.setattr(world, 'ground', lambda tournament, plot: grid)
    tournament = SimpleNamespace(state={'world_seed': 'forest', 'resource_geography': 2})
    return tournament, {'id': 1, 'x': 0, 'y': 0, 'terrain': 'land'}


def placed(entity_id, item, x, y, level=1):
    return {'id': entity_id, 'item': item, 'x': x, 'y': y, 'size': world.footprint(item), 'level': level}


def tiles_worked(tournament, plot, *entities):
    worked = world.worked(tournament, plot, SimpleNamespace(buildings=list(entities)))
    return {entity_id: len(tiles) for entity_id, tiles in worked.items()}


def test_a_building_works_its_own_ground_within_a_tile_of_its_walls(forest):
    tournament, plot = forest
    assert work_area(2) == 16 and work_area(3) == 25
    # In open forest, the four tiles it stands on and the twelve around them
    assert tiles_worked(tournament, plot, placed(1, 'lumber_camp', 4, 4)) == {1: 16}
    # The edge of the plot and ground of another kind give it nothing
    assert tiles_worked(tournament, plot, placed(1, 'lumber_camp', 0, 0)) == {1: 9}
    assert tiles_worked(tournament, plot, placed(1, 'lumber_camp', 10, 4)) == {1: 12}
    # Something that makes nothing works nothing
    assert tiles_worked(tournament, plot, placed(1, 'house', 4, 4)) == {}


def test_covered_tiles_give_nothing_and_a_tile_is_worked_by_the_building_founded_first(forest):
    tournament, plot = forest
    first, house = placed(1, 'lumber_camp', 4, 4), placed(2, 'house', 2, 4)
    # The house stands on two tiles of forest that the camp would have felled
    assert tiles_worked(tournament, plot, first, house) == {1: 14}
    # A second camp a tile away shares a column of forest with the first, which keeps it
    second = placed(3, 'lumber_camp', 7, 4)
    assert tiles_worked(tournament, plot, first, second) == {1: 16, 3: 12}
    assert tiles_worked(tournament, plot, second, first) == {1: 16, 3: 12}
    # Side by side each stands on forest the other would have felled, and every tile around them is worked once
    beside = placed(3, 'lumber_camp', 6, 4)
    assert tiles_worked(tournament, plot, first, beside) == {1: 14, 3: 10}
    # Four tiles apart, neither is in the other's way
    assert tiles_worked(tournament, plot, first, placed(3, 'lumber_camp', 8, 4)) == {1: 16, 3: 16}


def test_each_worked_tile_gives_the_same_at_every_level(forest):
    tournament, plot = forest
    source = {'richness': 0.8}
    row = SimpleNamespace(buildings=[placed(1, 'lumber_camp', 4, 4, level=3), placed(2, 'lumber_camp', 0, 0)])
    assert world.pace(tournament, plot, row, row.buildings[0], source) == pytest.approx(16 * TILE_YIELD * 3 * 0.8)
    assert world.pace(tournament, plot, row, row.buildings[1], source) == pytest.approx(9 * TILE_YIELD * 0.8)
    # Sixteen tiles give what a building made before tiles were counted
    tournament.state['resource_geography'] = 1
    assert world.pace(tournament, plot, row, row.buildings[1], source) == pytest.approx(20 * 0.8)


def test_a_camp_makes_what_its_tiles_give_and_loses_what_is_built_over(country_game):
    game = country_game
    plot, found = camp(game)
    tournament = fresh(game)
    richness = world.supply(tournament, plot, 'timber')['richness']
    assert found['work_area'] == 16 and 4 <= found['worked'] <= 16
    assert len(found['tiles']) == found['worked']
    assert found['rate'] == round(found['worked'] * TILE_YIELD * richness, 2)
    with freeze_time(game['start']):
        detail = services.get_plot(game['alice'], tournament.pk, plot['id'])
    timber = next(entry for entry in detail['supplies'] if entry['resource'] == 'timber')
    assert timber['tile_yield'] == round(TILE_YIELD * richness, 3)
    assert timber['draw'] == found['rate']
    with freeze_time(game['start'] + timedelta(hours=1)):
        state = services.get_state(game['alice'], tournament.pk)
    [row] = own(state)['output']
    assert (row['worked'], row['work_area'], row['hauled'], row['level']) == (found['worked'], 16, False, 1)
    assert row['rate'] == found['rate']
    assert row['stored'] == int(found['worked'] * TILE_YIELD * richness + 1e-9)
    # A barricade on a tile the camp works takes that tile from it
    spot = next(
        tuple(tile) for tile in found['tiles'] if not (0 <= tile[0] - found['x'] < 2 and 0 <= tile[1] - found['y'] < 2)
    )
    stand(game, plot, 'barricade', *spot)
    assert building(game, plot, found['id'])['worked'] == found['worked'] - 1


def test_a_site_stakes_out_its_tiles_but_makes_nothing_until_it_is_built(country_game):
    game = country_game
    plot, tile = resource_plot(game, 'timber')
    seed_goods(game, inventory={'timber': 20, 'stone': 20})
    with freeze_time(game['start']):
        state = act(
            game, 'queue_job', kind='build', item='lumber_camp', plot_id=plot['id'], tile_x=tile['x'], tile_y=tile['y']
        )
    site_id = state['jobs'][-1]['building_id']
    rising = building(game, plot, site_id)
    assert (rising['status'], rising['rate']) == ('constructing', 0)
    assert rising['worked'] == len(rising['tiles']) >= 4
    assert own(state)['output'] == []


def test_a_tournament_that_began_before_makes_the_same_wherever_a_building_stands(country_game):
    game = country_game
    legacy_ground(game)
    plot, found = camp(game)
    tournament = fresh(game)
    assert found['rate'] == round(20 * world.supply(tournament, plot, 'timber')['richness'], 2)
    assert 'worked' not in found and 'tiles' not in found
    with freeze_time(game['start']):
        detail = services.get_plot(game['alice'], tournament.pk, plot['id'])
        state = services.get_state(game['alice'], tournament.pk)
    assert all(entry['tile_yield'] is None for entry in detail['supplies'])
    assert detail['work_reach'] is None
    assert state['catalog']['work_reach'] is None and state['catalog']['tile_yield'] is None
    assert [(row['worked'], row['work_area']) for row in own(state)['output']] == [(None, None)]


# Wagons


def test_a_wagon_yard_costs_what_a_building_costs_and_reaches_further_at_each_level():
    assert RECIPES['wagon_yard'] == {**RECIPES['house']}
    assert BUILDINGS['wagon_yard'] == {'resource': None, 'size': 2}
    assert [haul_reach(level) for level in (1, 2, 5)] == [3, 4, 7]
    plot = {'x': 2, 'y': 1}
    yard = {'x': 6, 'y': 1, 'size': 2, 'level': 1}
    area = world.haul_area(plot, yard)
    assert area == (35, 14, 43, 22)
    assert world.haul_area(plot, {**yard, 'level': 3}) == (33, 12, 45, 24)
    # A building is served when any of it is within three tiles of the yard's walls
    assert world.within(area, plot, {'x': 2, 'y': 1, 'size': 2})
    assert not world.within(area, plot, {'x': 1, 'y': 1, 'size': 2})
    assert world.within(area, plot, {'x': 6, 'y': 5, 'size': 2})
    assert not world.within(area, plot, {'x': 6, 'y': 6, 'size': 2})
    # The plot to the north begins sixteen tiles up: the yard's wagons reach the last two rows of it
    assert world.within(area, {'x': 2, 'y': 0}, {'x': 6, 'y': 12, 'size': 3})
    assert not world.within(area, {'x': 2, 'y': 0}, {'x': 6, 'y': 11, 'size': 3})


def test_wagons_bring_in_what_the_buildings_near_a_yard_make(country_game):
    game = country_game
    plot, served = camp(game, stored=40)
    tournament = fresh(game)
    seed_goods(game, inventory={'timber': 20, 'stone': 20})
    x, y = near(tournament, plot, 'wagon_yard', served, 2)
    with freeze_time(game['start']):
        state = act(game, 'queue_job', kind='build', item='wagon_yard', plot_id=plot['id'], tile_x=x, tile_y=y)
        assert (own(state)['inventory']['timber'], own(state)['inventory']['stone']) == (0, 0)
        # A yard that is still being built sends no wagons
        assert own(state)['output'][0]['hauled'] is False and own(state)['output'][0]['stored'] == 40
        state = act(game, 'speed_up', job_id=state['jobs'][-1]['id'])
    [row] = own(state)['output']
    assert (row['hauled'], row['stored']) == (True, 0)
    assert own(state)['inventory']['timber'] == 40
    with freeze_time(game['start']):
        detail = services.get_plot(game['alice'], game['tournament'].pk, plot['id'])
        # Another country is told neither where the wagons go nor what they serve
        theirs = services.get_plot(game['bob'], game['tournament'].pk, plot['id'])
    assert next(entry for entry in detail['buildings'] if entry['id'] == served['id'])['hauled'] is True
    [reach] = detail['hauling']
    assert reach == {
        'x': max(0, x - 3),
        'y': max(0, y - 3),
        'width': min(TILE_SIZE, x + 5) - max(0, x - 3),
        'height': min(TILE_SIZE, y + 5) - max(0, y - 3),
    }
    assert theirs['hauling'] is None and all('hauled' not in entry for entry in theirs['buildings'])
    assert detail['work_reach'] == theirs['work_reach'] == 1
    # Everything the camp makes from now on arrives by itself, with nobody collecting
    with freeze_time(game['start'] + timedelta(hours=3)):
        state = services.get_state(game['alice'], game['tournament'].pk)
    assert (state['catalog']['work_reach'], state['catalog']['tile_yield']) == (1, 1.25)
    made = own(state)['inventory']['timber'] - 40
    assert made == int(3 * served['rate'] + 1e-6) > 0
    assert own(state)['output'][0]['stored'] == 0


def test_wagons_leave_what_is_out_of_reach_and_what_the_store_has_no_room_for(country_game):
    game = country_game
    plot, served = camp(game, stored=100)
    tournament = fresh(game)
    stand(game, plot, 'wagon_yard', *near(tournament, plot, 'wagon_yard', served, 2))
    # A quarry on land the wagons do not reach
    other, tile = next(
        (candidate, corner)
        for candidate in tournament.state['plots']
        if candidate['tribe_id'] == 1
        and candidate['id'] != plot['id']
        and world.supply(tournament, candidate, 'stone')
        and max(abs(candidate['x'] - plot['x']), abs(candidate['y'] - plot['y'])) > 1
        for corner in [site(tournament, candidate, 'quarry')]
        if corner
    )
    quarry = stand(game, other, 'quarry', *tile, stored=50)
    with freeze_time(game['start']):
        state = services.get_state(game['alice'], game['tournament'].pk)
        room = own(state)['storage']['materials']
        # The camp's 100 timber came in at once. Now the warehouse has room for 30 more of anything.
        assert own(state)['inventory']['timber'] == 100
        output = {row['id']: row for row in own(state)['output']}
        assert (output[served['id']]['stored'], output[quarry]['stored']) == (0, 50)
        assert (output[served['id']]['hauled'], output[quarry]['hauled']) == (True, False)
        seed_goods(game, inventory={'coal': room['capacity'] - room['used'] - 30})
    with freeze_time(game['start'] + timedelta(hours=40)):
        state = services.get_state(game['alice'], game['tournament'].pk)
    output = {row['id']: row for row in own(state)['output']}
    # The wagons filled the warehouse, and the camp filled up and stopped as any full building does
    assert own(state)['inventory']['timber'] == 130
    assert own(state)['storage']['materials']['used'] == own(state)['storage']['materials']['capacity']
    assert (output[served['id']]['stored'], output[served['id']]['rate']) == (100, 0)
    # Nobody came for the quarry's stone
    assert output[quarry]['stored'] == 100 and own(state)['inventory'].get('stone', 0) == 0


def test_wagons_cross_onto_the_plots_beside_the_yard(country_game):
    game = country_game
    tournament = fresh(game)
    plots = {(p['x'], p['y']): p for p in tournament.state['plots']}
    # Land of the country with sea straight to the west or the south of it
    land, sea, west = next(
        (p, plots[p['x'] + dx, p['y'] + dy], dx == -1)
        for p in tournament.state['plots']
        if p['tribe_id'] == 1 and p['terrain'] == 'land'
        for dx, dy in ((-1, 0), (0, 1))
        if plots.get((p['x'] + dx, p['y'] + dy), {}).get('terrain') == 'sea'
    )
    sea['tribe_id'] = 1
    tournament.save(update_fields=['state'])
    PlotState.objects.filter(tournament=tournament, plot_id=land['id']).update(buildings=[])
    # The yard stands at the shore, one dock right across it and another far out
    yard, close, far = ((0, 6), (13, 6), (5, 6)) if west else ((6, 14), (6, 0), (6, 8))
    stand(game, land, 'wagon_yard', *yard)
    near_dock = stand(game, sea, 'dock', *close, stored=25)
    far_dock = stand(game, sea, 'dock', *far, stored=25)
    with freeze_time(game['start']):
        state = services.get_state(game['alice'], game['tournament'].pk)
        detail = services.get_plot(game['alice'], game['tournament'].pk, sea['id'])
    output = {row['id']: row for row in own(state)['output']}
    assert (output[near_dock]['hauled'], output[near_dock]['stored']) == (True, 0)
    assert (output[far_dock]['hauled'], output[far_dock]['stored']) == (False, 25)
    # Fish goes to the food store, as it does when a citizen collects it
    assert own(state)['inventory']['fish'] == 25
    # Three tiles of the sea plot are within the wagons' reach, along the eight tiles the yard covers
    assert detail['hauling'] == [
        {'x': 13, 'y': 3, 'width': 3, 'height': 8} if west else {'x': 3, 'y': 0, 'width': 8, 'height': 3}
    ]


# Standing work


@pytest.fixture
def furnace(country_game):
    game = country_game
    plot = next(p for p in fresh(game).state['plots'] if p['tribe_id'] == 1 and p['terrain'] == 'land')
    x, y = site(
        fresh(game),
        plot,
        'furnace',
        PlotState.objects.filter(tournament=game['tournament'], plot_id=plot['id']).first(),
    )
    game.update(plot=plot, furnace=stand(game, plot, 'furnace', x, y))
    return game


def order(game, *, at=None, user=None, building_id=None, **data):
    with freeze_time(at or game['start']):
        return act(
            game, 'set_order', user=user, plot_id=game['plot']['id'], building_id=building_id or game['furnace'], **data
        )


def at(game, seconds):
    with freeze_time(game['start'] + timedelta(seconds=seconds)):
        return own(services.get_state(game['alice'], game['tournament'].pk))


def test_a_furnace_keeps_making_ingots_until_the_warehouse_holds_enough(furnace):
    game = furnace
    seed_goods(game, inventory={'iron_ore': 100, 'coal': 50})
    state = order(game, item='iron_ingot', keep=5)
    assert state['notice'] == 'The furnace keeps making iron ingots until the warehouse holds 5.'
    country = own(state)
    # The materials of the first ingot left the warehouse at once, and still take up their room in it
    assert (country['inventory']['iron_ore'], country['inventory']['coal']) == (98, 49)
    assert country['reserved'] == {'iron_ore': 2, 'coal': 1}
    assert country['storage']['materials']['used'] == 150
    [work] = country['orders']
    assert work == {
        'building_id': game['furnace'],
        'plot_id': game['plot']['id'],
        'building': 'furnace',
        'level': 1,
        'item': 'iron_ingot',
        'keep': 5,
        'held': 0,
        'state': 'working',
        'missing': {},
        'seconds_each': 180,
        'progress': 0,
        'made': 0,
        'user_id': game['alice'].pk,
    }
    assert building(game, game['plot'], game['furnace'])['order'] == {
        k: v
        for k, v in work.items()
        if k in ('item', 'keep', 'held', 'state', 'missing', 'seconds_each', 'progress', 'made', 'user_id')
    }
    # Nobody else is told what a country's furnace is doing
    assert 'order' not in building(game, game['plot'], game['furnace'], user=game['bob'])
    assert own(state, 2)['orders'] is None
    # Each ingot takes the furnace three minutes, however often anyone looks
    assert at(game, 100)['orders'][0]['progress'] == 100
    country = at(game, 400)
    assert (country['inventory']['iron_ingot'], country['orders'][0]['made'], country['orders'][0]['progress']) == (
        2,
        2,
        40,
    )
    country = at(game, 3600)
    # Five are kept and the furnace rests: it used the ore and coal of five ingots and holds none back
    assert country['inventory'] == {**country['inventory'], 'iron_ingot': 5, 'iron_ore': 90, 'coal': 45}
    assert (country['orders'][0]['state'], country['orders'][0]['made'], country['reserved']) == ('kept', 5, {})
    # It starts again as soon as the warehouse holds fewer than it was told to keep
    seed_goods(game, inventory={'iron_ingot': 3})
    country = at(game, 3600 + 30)
    assert country['orders'][0]['state'] == 'working'
    country = at(game, 3600 + 30 + 360)
    assert (country['inventory']['iron_ingot'], country['orders'][0]['state']) == (5, 'kept')
    assert Activity.objects.filter(
        tournament=game['tournament'], text='set the furnace to keep making iron ingots until the warehouse holds 5.'
    ).exists()


def test_a_furnace_waits_for_a_missing_material_and_goes_faster_at_a_higher_level(furnace):
    game = furnace
    seed_goods(game, inventory={'iron_ore': 100})
    country = own(order(game, item='iron_ingot', keep=50))
    assert (country['orders'][0]['state'], country['orders'][0]['missing']) == ('waiting', {'coal': 1})
    assert country['inventory']['iron_ore'] == 100 and country['reserved'] == {}
    assert at(game, 3600).get('inventory', {}).get('iron_ingot', 0) == 0
    seed_goods(game, inventory={'coal': 50})
    tournament = fresh(game)
    row = PlotState.objects.get(tournament=tournament, plot_id=game['plot']['id'])
    next(entity for entity in row.buildings if entity['id'] == game['furnace'])['level'] = 2
    row.save()
    # A level-two furnace makes an ingot in half the time
    country = at(game, 3600 + 900)
    assert country['orders'][0]['seconds_each'] == 90
    assert country['inventory']['iron_ingot'] == 10


def test_the_amount_to_keep_can_change_and_stopping_returns_the_materials(furnace):
    game = furnace
    seed_goods(game, inventory={'iron_ore': 10, 'coal': 10})
    order(game, item='iron_ingot', keep=5)
    # Only the amount changed, so the ingot under way carries on
    country = own(order(game, at=game['start'] + timedelta(seconds=100), item='iron_ingot', keep=9))
    assert (country['orders'][0]['keep'], country['orders'][0]['progress']) == (9, 100)
    state = order(game, at=game['start'] + timedelta(seconds=120), item=None)
    assert state['notice'] == 'The furnace stopped making iron ingots.'
    country = own(state)
    assert country['orders'] == [] and country['reserved'] == {}
    assert (country['inventory']['iron_ore'], country['inventory']['coal']) == (10, 10)
    with pytest.raises(ValidationError, match='The furnace is not making anything by itself'):
        order(game, at=game['start'] + timedelta(seconds=130), item=None)


def test_a_demolished_furnace_returns_the_materials_of_the_item_it_was_making(furnace):
    game = furnace
    seed_goods(game, inventory={'iron_ore': 10, 'coal': 10})
    order(game, item='iron_ingot', keep=5)
    tournament = fresh(game)
    tournament.state['tribes'][0]['leader_id'] = game['alice'].pk
    tournament.save(update_fields=['state'])
    with freeze_time(game['start']):
        state = act(game, 'demolish_building', plot_id=game['plot']['id'], building_id=game['furnace'])
    country = own(state)
    assert (country['inventory']['iron_ore'], country['inventory']['coal']) == (10, 10)
    assert country['orders'] == [] and country['reserved'] == {}


def test_standing_work_is_set_only_for_what_the_building_makes_and_the_country_knows(furnace):
    game = furnace
    seed_goods(game, inventory={'iron_ore': 10, 'coal': 10})
    with pytest.raises(ValidationError, match='Choose a valid item'):
        order(game, item='pickaxe', keep=5)
    for keep in (None, 0, 2.5, '5'):
        with pytest.raises(ValidationError, match='keep must be a whole number'):
            order(game, item='iron_ingot', **({} if keep is None else {'keep': keep}))
    yard = stand(
        game,
        game['plot'],
        'wagon_yard',
        *site(
            fresh(game),
            game['plot'],
            'wagon_yard',
            PlotState.objects.get(tournament=game['tournament'], plot_id=game['plot']['id']),
        ),
    )
    with pytest.raises(ValidationError, match='Choose a finished furnace, workshop or plant'):
        order(game, building_id=yard, item='iron_ingot', keep=5)
    with pytest.raises(PermissionDenied):
        order(game, user=game['bob'], item='iron_ingot', keep=5)
    # Bronze is made at the furnace, and the country has not learned it
    with pytest.raises(ValidationError, match='Research bronze at School 1 first'):
        order(game, item='bronze', keep=5)
    assert at(game, 0)['orders'] == []


def test_a_refinery_gives_off_sulfur_with_every_fifth_fuel_it_makes_by_itself(furnace):
    game = furnace
    tournament = fresh(game)
    tournament.state['tribes'][0]['known_recipes'].append('fuel')
    tournament.save(update_fields=['state'])
    row = PlotState.objects.get(tournament=tournament, plot_id=game['plot']['id'])
    refinery = stand(game, game['plot'], 'refinery', *site(tournament, game['plot'], 'refinery', row))
    seed_goods(game, inventory={'oil': 40})
    order(game, building_id=refinery, item='fuel', keep=100)
    country = at(game, 1200 * 11)
    assert (country['inventory']['fuel'], country['inventory']['sulfur'], country['inventory']['oil']) == (11, 2, 16)
