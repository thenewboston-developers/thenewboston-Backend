from types import SimpleNamespace

import pytest
from rest_framework.exceptions import ValidationError

from thenewboston.tribes.countries import COUNTRIES, HEIGHT, WIDTH, world_plots
from thenewboston.tribes.rules import DEFENSE_SIZES, DEFENSES, FINITE, catalog
from thenewboston.tribes.world import (
    deposit_for,
    founding_plots,
    layout,
    public_building,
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
    tiles, veins = layout(tournament(), land)
    validate_placement(tournament(), land, 'house', 0, 0, SimpleNamespace(buildings=[]))
    food = COUNTRIES[code]['food']
    if food == 'fish':
        sea = next(plot for plot in own if plot['terrain'] == 'sea')
        tiles, veins = layout(tournament(), sea)
        assert {tile['terrain'] for tile in tiles} == {'water'}
    assert any(veins[tile['vein_id']]['resource'] == food for tile in tiles)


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
    tiles, veins = layout(tournament(), capital)
    mineral = {(tile['x'], tile['y']) for tile in tiles if veins[tile['vein_id']]['resource'] in FINITE}
    empty = SimpleNamespace(buildings=[])
    sites = town_sites(tournament(), capital, empty, 2)
    assert sites[:4] == [(0, 0), (2, 0), (0, 2), (2, 2)]
    assert len(set(sites)) == len(sites)
    for x, y in sites:
        assert x % 2 == y % 2 == 0
        assert not {(x, y), (x + 1, y), (x, y + 1), (x + 1, y + 1)} & mineral
        validate_placement(tournament(), capital, 'house', x, y, empty)
    # A farm on the corner reaches into all four sites of the home cell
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


def test_tiles_are_deterministic_without_storing_arrays_and_seed_changes_richness():
    plot = next(plot for plot in world_plots([]) if plot['country_code'] == 'US')
    first = layout(tournament(), plot)
    assert first == layout(tournament(), plot)
    assert first != layout(tournament('another-private-seed'), plot)
    assert len(first[0]) == 256
    assert all('richness' not in tile and 'capacity' not in tile for tile in first[0])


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
    assert catalog()['defense_sizes'] == {'barricade': 1, 'stone_wall': 1, 'fortress': 2}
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


def test_construction_does_not_disclose_deposit_yield_for_cancelled_surveys():
    plot = {'id': 1, 'terrain': 'land', 'country_code': 'US'}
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
    row = SimpleNamespace(deposits={})
    hidden = public_building(tournament(), plot, building, row, True)
    assert hidden['rate'] == 0 and hidden['remaining_seconds'] is None
    building['status'] = 'ready'
    finished = public_building(tournament(), plot, building, row, True)
    assert finished['rate'] > 0 and finished['remaining_seconds'] > 0
    assert deposit_for(tournament(), plot, building)['capacity'] < float('inf')


def test_layout_cache_is_immutable_and_outside_persisted_state():
    game = tournament()
    plot = {'id': 1, 'terrain': 'land', 'country_code': 'US'}
    first = layout(game, plot)
    assert layout(game, plot) is first
    with pytest.raises(TypeError):
        first[0][0]['terrain'] = 'water'
    with pytest.raises(TypeError):
        first[1]['0:0']['richness'] = 999
    assert '_tile_layouts' not in game.state
