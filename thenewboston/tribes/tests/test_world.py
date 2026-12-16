from types import SimpleNamespace

import pytest
from rest_framework.exceptions import ValidationError

from thenewboston.tribes import world
from thenewboston.tribes.countries import COUNTRIES, HEIGHT, WIDTH, world_plots
from thenewboston.tribes.rules import BASE_RESOURCES, BUILDINGS, DEFENSE_SIZES, DEFENSES, FINITE, TOWN, catalog
from thenewboston.tribes.world import (
    founding_plots,
    layout,
    patches,
    public_building,
    supply_for,
    town_sites,
    validate_placement,
)


def tournament(seed='fixed-private-seed'):
    return SimpleNamespace(state={'world_seed': seed, 'tribes': []})


def test_world_is_connected_and_nonparticipating_countries_are_unclaimed():
    plots = world_plots([{'id': 1, 'country_code': 'US'}])
    assert len(plots) == WIDTH * HEIGHT
    assert len({(plot['x'], plot['y']) for plot in plots}) == WIDTH * HEIGHT
    assert {plot['terrain'] for plot in plots} == {'land', 'sea'}
    assert all(plot['tribe_id'] is None for plot in plots if plot['country_code'] != 'US')
    for code, template in COUNTRIES.items():
        assert template['starting_size'] > 0
        assert any(plot['country_code'] == code for plot in plots)
        assert sum(template['terrain_shares'].values()) == pytest.approx(1)


@pytest.mark.parametrize('code', list(COUNTRIES))
def test_every_country_has_food_and_habitable_land(code):
    plots = world_plots([{'id': 1, 'country_code': code}])
    own = [plot for plot in plots if plot['tribe_id'] == 1]
    land = next(plot for plot in own if plot['terrain'] == 'land')
    tiles, supplies = layout(tournament(), land)
    validate_placement(tournament(), land, 'house', 0, 0, SimpleNamespace(buildings=[]))
    food = COUNTRIES[code]['food']
    if food == 'fish':
        sea = next(plot for plot in own if plot['terrain'] == 'sea')
        tiles, supplies = layout(tournament(), sea)
        assert {tile['terrain'] for tile in tiles} == {'water'}
        # The sea holds fish and nothing else
        assert list(supplies) == ['fish']
    assert any(tile['resource'] == food for tile in tiles)
    assert supplies[food]['capacity'] > 0


@pytest.mark.parametrize('code', ['IL', 'PS'])
def test_one_plot_countries_have_room_for_their_town_and_first_houses_even_with_rich_minerals(code, monkeypatch):
    # Force every random patch to be mineral ground: a small country's town must still fit.
    monkeypatch.setattr(world.random.Random, 'choices', lambda *args, **kwargs: ['stone'])
    plots = world_plots([{'id': 1, 'country_code': code}])
    [plot] = [plot for plot in plots if plot['tribe_id'] == 1]
    game = tournament()
    row = SimpleNamespace(buildings=[])
    for item in [*TOWN, 'house', 'house', 'house', 'house']:
        size = world.footprint(item)
        x, y = town_sites(game, plot, row, size)[0]
        validate_placement(game, plot, item, x, y, row)
        row.buildings.append({'id': len(row.buildings) + 1, 'x': x, 'y': y, 'size': size})


def test_founding_land_starts_at_the_capital_and_leaves_out_sea_and_claimed_land():
    def plot(plot_id, x, y, terrain='land', code='US', tribe_id=1):
        return {'id': plot_id, 'x': x, 'y': y, 'terrain': terrain, 'country_code': code, 'tribe_id': tribe_id}

    country = {'id': 1, 'country_code': 'US'}
    # Three home plots in a row: the middle one is the capital, and of two equally near the lower id comes first
    row = [plot(1, 0, 0), plot(2, 1, 0), plot(3, 2, 0)]
    assert [p['id'] for p in founding_plots(row, country)] == [2, 1, 3]
    assert [p['id'] for p in founding_plots(row[:2], country)] == [1, 2]
    others = [
        plot(4, 1, 1, terrain='sea'),
        plot(5, 1, 2, code=None),
        plot(6, 1, 3, code='IN', tribe_id=2),
        plot(7, 1, 4, tribe_id=None),
    ]
    assert [p['id'] for p in founding_plots([*row, *others], country)] == [2, 1, 3]
    assert founding_plots(others, country) == []
    # Once kickoff has chosen the capital it stays the capital, whatever land the country gains or loses
    assert [p['id'] for p in founding_plots(row, {**country, 'capital_id': 3})] == [3, 2, 1]
    assert [p['id'] for p in founding_plots([*row, plot(8, 3, 0), plot(9, 4, 0)], {**country, 'capital_id': 2})] == [
        2,
        1,
        3,
        8,
        9,
    ]


@pytest.mark.parametrize('code', list(COUNTRIES))
def test_town_sites_fill_the_home_corner_first_and_avoid_minerals_and_buildings(code):
    plots = world_plots([{'id': 1, 'country_code': code}])
    capital = founding_plots(plots, {'id': 1, 'country_code': code})[0]
    mineral = {(tile['x'], tile['y']) for tile in layout(tournament(), capital)[0] if tile['resource'] in FINITE}
    empty = SimpleNamespace(buildings=[])
    sites = town_sites(tournament(), capital, empty, 2)
    assert sites[:4] == [(0, 0), (2, 0), (0, 2), (2, 2)]
    assert len(set(sites)) == len(sites)
    for x, y in sites:
        assert x % 2 == y % 2 == 0
        assert not {(x, y), (x + 1, y), (x, y + 1), (x + 1, y + 1)} & mineral
        validate_placement(tournament(), capital, 'house', x, y, empty)
    # A building three tiles wide on the corner reaches into all four sites of the home cell
    farm = SimpleNamespace(buildings=[{'id': 1, 'x': 0, 'y': 0, 'size': 3}])
    assert town_sites(tournament(), capital, farm, 2) == sites[4:]
    # A warehouse or food store takes a cell of its own, the home cell first, and never ground a house stands on
    large = town_sites(tournament(), capital, empty, 3)
    assert large[0] == (0, 0)
    for x, y in large:
        assert x % 4 == y % 4 == 0
        assert not {(x + dx, y + dy) for dx in range(3) for dy in range(3)} & mineral
        validate_placement(tournament(), capital, 'warehouse', x, y, empty)
    house = SimpleNamespace(buildings=[{'id': 1, 'x': 2, 'y': 2, 'size': 2}])
    assert town_sites(tournament(), capital, house, 3) == large[1:]
    # As a last resort ground that holds a mineral counts as free too, in the same order. Ground a building stands
    # on never does.
    anywhere = town_sites(tournament(), capital, empty, 2, on_veins=True)
    assert len(anywhere) == 64 and [site for site in anywhere if site in sites] == sites
    assert len(town_sites(tournament(), capital, house, 3, on_veins=True)) == 15


def test_tiles_are_deterministic_without_storing_arrays_and_seed_changes_richness():
    plot = next(plot for plot in world_plots([]) if plot['country_code'] == 'US')
    first = layout(tournament(), plot)
    assert first == layout(tournament(), plot)
    assert first != layout(tournament('another-private-seed'), plot)
    assert len(first[0]) == 256
    assert all('richness' not in tile and 'capacity' not in tile for tile in first[0])


def test_one_supply_of_each_resource_adds_up_every_patch_of_it():
    for plot in ({'id': 1, 'terrain': 'land', 'country_code': 'US'}, {'id': 2, 'terrain': 'sea', 'country_code': None}):
        tiles, supplies = layout(tournament(), plot)
        drawn = patches(tournament(), plot)
        # Sixteen patches of four by four tiles cover the plot, and each tile holds its patch's resource
        assert sorted((column, row) for column, row, *_ in drawn) == [(x, y) for x in range(4) for y in range(4)]
        held = {(tile['x'], tile['y']): tile['resource'] for tile in tiles}
        for column, row, resource, _, _ in drawn:
            assert {held[column * 4 + dx, row * 4 + dy] for dx in range(4) for dy in range(4)} == {resource}
        assert set(supplies) == {resource for _, _, resource, _, _ in drawn}
        for resource, supply in supplies.items():
            own = [(richness, amount) for _, _, found, richness, amount in drawn if found == resource]
            assert supply['resource'] == resource
            assert supply['capacity'] == sum(amount for _, amount in own)
            assert supply['regrowth'] == pytest.approx(sum(20 * richness for richness, _ in own))
            assert supply['richness'] == pytest.approx(sum(richness for richness, _ in own) / len(own))
            assert supply['renewable'] == (resource not in FINITE)


@pytest.mark.parametrize(
    'item', [item for item, building in BUILDINGS.items() if building['resource'] in BASE_RESOURCES]
)
def test_a_production_building_stands_on_the_ground_it_works(item):
    resource, size = BUILDINGS[item]['resource'], BUILDINGS[item]['size']
    plot = (
        {'id': 2, 'terrain': 'sea', 'country_code': None}
        if item == 'dock'
        else next(
            candidate
            for candidate in ({'id': number, 'terrain': 'land', 'country_code': 'US'} for number in range(1, 200))
            if resource in layout(tournament(), candidate)[1]
        )
    )
    empty = SimpleNamespace(buildings=[])
    held = {(tile['x'], tile['y']): tile['resource'] for tile in layout(tournament(), plot)[0]}

    def stands(x, y):
        return {held[x + dx, y + dy] for dx in range(size) for dy in range(size)} == {resource}

    spots = [(x, y) for x in range(17 - size) for y in range(17 - size)]
    x, y = next(spot for spot in spots if stands(*spot))
    assert validate_placement(tournament(), plot, item, x, y, empty) == size
    away = [spot for spot in spots if not stands(*spot)]
    if item == 'dock':
        # The sea is water all over
        assert not away
        return
    # A footprint that only partly covers its ground is refused like one that misses it
    assert any(resource in {held[x + dx, y + dy] for dx in range(size) for dy in range(size)} for x, y in away)
    for x, y in away:
        with pytest.raises(ValidationError, match=f'{item.replace("_", " ")} must stand on '):
            validate_placement(tournament(), plot, item, x, y, empty)


def test_a_refused_spot_names_the_ground_the_building_needs():
    empty = SimpleNamespace(buildings=[])
    wanted = {
        'lumber_camp': 'A lumber camp must stand on forest.',
        'quarry': 'A quarry must stand on rock.',
        'iron_mine': 'An iron mine must stand on an iron deposit.',
        'coal_mine': 'A coal mine must stand on a coal deposit.',
        'farm': 'A farm must stand on grass.',
        'oil_well': 'An oil well must stand on an oil field.',
    }
    plot = {'id': 1, 'terrain': 'land', 'country_code': 'US'}
    held = {(tile['x'], tile['y']): tile['resource'] for tile in layout(tournament(), plot)[0]}
    for item, sentence in wanted.items():
        x, y = next(spot for spot, resource in held.items() if resource != BUILDINGS[item]['resource'])
        x, y = min(x, 16 - BUILDINGS[item]['size']), min(y, 16 - BUILDINGS[item]['size'])
        with pytest.raises(ValidationError) as refusal:
            validate_placement(tournament(), plot, item, x, y, empty)
        assert refusal.value.detail[0] == sentence
    # Hides are found in wilderness, and on frozen ground in a frozen country
    for code, sentence in (
        ('US', 'A hunting lodge must stand on wilderness.'),
        ('CA', 'A hunting lodge must stand on frozen ground.'),
    ):
        plot = {'id': 1, 'terrain': 'land', 'country_code': code}
        x, y = next(
            (tile['x'], tile['y'])
            for tile in layout(tournament(), plot)[0]
            if tile['resource'] != 'animal_hide' and tile['x'] < 15 and tile['y'] < 15
        )
        with pytest.raises(ValidationError) as refusal:
            validate_placement(tournament(), plot, 'hunting_lodge', x, y, empty)
        assert refusal.value.detail[0] == sentence


def test_building_reservations_and_land_sea_rules():
    plot = {'id': 1, 'terrain': 'land', 'country_code': 'US'}
    row = SimpleNamespace(buildings=[{'id': 1, 'x': 0, 'y': 0, 'size': 3}])
    with pytest.raises(ValidationError, match='occupied'):
        validate_placement(tournament(), plot, 'farm', 2, 2, row)
    with pytest.raises(ValidationError, match='inside'):
        validate_placement(tournament(), plot, 'farm', 15, 15, row)
    with pytest.raises(ValidationError, match='sea'):
        validate_placement(tournament(), plot, 'war_galley', 6, 6, row)
    with pytest.raises(ValidationError, match='sea'):
        validate_placement(tournament(), {**plot, 'terrain': 'sea'}, 'house', 6, 6, row)


def test_barricade_and_stone_wall_cover_one_tile_and_the_fortress_keeps_two():
    assert set(DEFENSE_SIZES) == set(DEFENSES)
    assert {item: catalog()['defense_sizes'][item] for item in ('barricade', 'stone_wall', 'fortress')} == {
        'barricade': 1,
        'stone_wall': 1,
        'fortress': 2,
    }
    plot = {'id': 1, 'terrain': 'land', 'country_code': 'US'}
    row = SimpleNamespace(buildings=[{'id': 1, 'x': 4, 'y': 4, 'size': 1}])
    for item in ('barricade', 'stone_wall'):
        # One fits on every tile around another, and on the plot's last tile
        for x, y in ((3, 4), (5, 4), (4, 3), (4, 5), (15, 15)):
            assert validate_placement(tournament(), plot, item, x, y, row) == 1
        with pytest.raises(ValidationError, match='occupied'):
            validate_placement(tournament(), plot, item, 4, 4, row)
    assert validate_placement(tournament(), plot, 'fortress', 5, 4, row) == 2
    with pytest.raises(ValidationError, match='occupied'):
        validate_placement(tournament(), plot, 'fortress', 3, 3, row)
    with pytest.raises(ValidationError, match='inside'):
        validate_placement(tournament(), plot, 'fortress', 15, 15, row)


def test_construction_does_not_disclose_the_grounds_yield_for_cancelled_surveys():
    plot = next(
        candidate
        for candidate in (
            {'id': number, 'terrain': 'land', 'country_code': 'US', 'tribe_id': 1} for number in range(1, 200)
        )
        if 'iron_ore' in layout(tournament(), candidate)[1]
    )
    building = {
        'id': 1,
        'item': 'iron_mine',
        'x': 0,
        'y': 0,
        'size': 2,
        'level': 1,
        'status': 'constructing',
        'stored': 0,
    }
    row = SimpleNamespace(supplies={})
    hidden = public_building(tournament(), plot, building, row, True)
    assert hidden['rate'] == 0 and hidden['remaining_seconds'] is None
    building['status'] = 'ready'
    finished = public_building(tournament(), plot, building, row, True)
    assert finished['rate'] > 0 and finished['remaining_seconds'] > 0
    # The mine works the plot's whole supply of iron ore, wherever on the plot it stands
    assert supply_for(tournament(), plot, building) == layout(tournament(), plot)[1]['iron_ore']
    # A mine left standing on a plot whose ground holds no iron ore has nothing to work
    bare = next(
        candidate
        for candidate in (
            {'id': number, 'terrain': 'land', 'country_code': 'US', 'tribe_id': 1} for number in range(1, 200)
        )
        if 'iron_ore' not in layout(tournament(), candidate)[1]
    )
    assert supply_for(tournament(), bare, building) is None
    idle = public_building(tournament(), bare, building, row, True)
    assert idle['rate'] == 0 and idle['remaining_seconds'] is None


def test_layout_cache_is_immutable_and_outside_persisted_state():
    game = tournament()
    plot = {'id': 1, 'terrain': 'land', 'country_code': 'US'}
    first = layout(game, plot)
    assert layout(game, plot) is first
    with pytest.raises(TypeError):
        first[0][0]['terrain'] = 'water'
    with pytest.raises(TypeError):
        first[1][first[0][0]['resource']]['richness'] = 999
    with pytest.raises(TypeError):
        first[1]['gold'] = {}
    assert '_tile_layouts' not in game.state
