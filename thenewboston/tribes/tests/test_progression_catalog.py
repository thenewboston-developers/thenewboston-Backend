"""Progression graphs and actual world deposits, including absent producer countries."""

from collections import Counter, defaultdict
from itertools import combinations
from types import SimpleNamespace

import pytest
from rest_framework.exceptions import ValidationError

from thenewboston.tribes import world
from thenewboston.tribes.countries import COUNTRIES, world_plots
from thenewboston.tribes.progression import (
    BURNS,
    CATEGORIES,
    DEFENSE_CATEGORIES,
    RESOURCE_ORIGINS,
    RESOURCE_RESEARCH_LEVELS,
    URANIUM_PATCHES,
)
from thenewboston.tribes.rules import (
    BASE_RESOURCES,
    BUILDINGS,
    DEFENSES,
    FACILITIES,
    OPENING_STOCK,
    RECIPES,
    RESOURCES,
    UNITS,
    catalog,
)


def game(seed='era-progression', *, expanded=True, plots=None):
    return SimpleNamespace(
        state={
            'world_seed': seed,
            'tribes': [],
            'plots': plots or [],
            **({'resource_geography': 1} if expanded else {}),
        }
    )


def test_complete_catalog_has_reachable_recipe_tree_and_facilities():
    assert len(UNITS) == 36
    assert len(DEFENSES) == 23
    assert set(UNITS) | set(DEFENSES) | set(BUILDINGS) <= RECIPES.keys()
    assert set(DEFENSE_CATEGORIES) == set(DEFENSES)
    assert all(set(stops) <= set(CATEGORIES) for stops in DEFENSE_CATEGORIES.values())
    assert BURNS == {'stake_fence', 'barricade', 'palisade'}
    assert DEFENSE_CATEGORIES['fortress'] == ['ground', 'artillery']
    assert DEFENSE_CATEGORIES['fallout_shelter'] == []
    assert all(unit['category'] in CATEGORIES for unit in UNITS.values())
    assert {item for item, unit in UNITS.items() if unit['nuclear']} == {'atomic_bomber', 'nuclear_missile'}
    assert UNITS['nuclear_missile']['unlimited_range']
    assert all(recipe['facility'] is None or recipe['facility'] in FACILITIES for recipe in RECIPES.values())
    # Topologically unlock the whole crafting tree, respecting each era. Cycles,
    # misspelled ingredients and inaccessible earlier-era recipes leave a residue.
    known = set(RESOURCES)
    for level in range(7):
        remaining = {item for item, recipe in RECIPES.items() if recipe['research_level'] <= level} - known
        while remaining:
            ready = {item for item in remaining if set(RECIPES[item]['inputs']) <= known}
            assert ready, f'Unreachable recipes at level {level}: {remaining}'
            known |= ready
            remaining -= ready
    assert set(RECIPES) <= known
    assert all(
        RESOURCE_RESEARCH_LEVELS.get(ingredient, 0) <= recipe['research_level']
        for recipe in RECIPES.values()
        for ingredient in recipe['inputs']
    )
    assert set(OPENING_STOCK).isdisjoint(RESOURCE_ORIGINS)
    assert catalog()['resource_research_levels']['uranium_ore'] == 6


def test_existing_recipes_and_statistics_keep_their_values():
    assert UNITS['catapult']['damage'] == 80
    assert UNITS['trebuchet']['range'] == 3
    assert RECIPES['bombard']['inputs'] == {'iron_ingot': 40, 'coal': 20, 'oil': 10}
    assert RECIPES['bombard']['seconds'] == 21600
    assert RECIPES['war_galley']['inputs'] == {'lumber': 30, 'iron_ingot': 10, 'oil': 5}
    assert RECIPES['barricade']['seconds'] == 2400
    assert RECIPES['fortress']['seconds'] == 28800
    assert RECIPES['iron_ingot']['research_level'] == 0
    assert RECIPES['battering_ram']['research_level'] == 1
    assert RECIPES['fortress']['research_level'] == 2
    assert RECIPES['bombard']['research_level'] == 3


@pytest.mark.parametrize('seed', ['era-progression', 'different-world'])
def test_actual_geography_matches_every_supplier_and_exactly_eight_uranium_patches(seed):
    plots = world_plots([])
    tournament = game(seed)
    found = defaultdict(set)
    uranium = Counter()
    uranium_plots = set()
    for plot in plots:
        drawn = world.patches(tournament, plot)
        if plot['terrain'] == 'sea':
            assert {resource for _, _, resource, _, _ in drawn} == {'fish'}
            continue
        resources = {resource for _, _, resource, _, _ in drawn}
        assert {'flint', 'clay'} <= resources
        for _, _, resource, _, _ in drawn:
            if resource in RESOURCE_ORIGINS:
                found[resource].add(plot['country_code'])
            if resource == 'uranium_ore':
                uranium[plot['country_code']] += 1
                uranium_plots.add(plot['id'])
    assert dict(found) == {resource: set(origins) for resource, origins in RESOURCE_ORIGINS.items()}
    assert uranium == URANIUM_PATCHES
    assert sum(uranium.values()) == len(uranium_plots) == 8


def test_deposits_do_not_depend_on_which_countries_participate():
    absent = world_plots([])
    participating = world_plots([{'id': i, 'country_code': code} for i, code in enumerate(COUNTRIES, 1)])
    first, second = game(), game()
    for left, right in zip(absent, participating, strict=True):
        if left['terrain'] == 'land' and left['country_code']:
            assert left['tribe_id'] is None
            assert world.patches(first, left) == world.patches(second, right)


def test_legacy_tournaments_keep_the_original_resource_terrain():
    tournament = game(expanded=False)
    for code in COUNTRIES:
        plot = next(plot for plot in world_plots([]) if plot['country_code'] == code and plot['terrain'] == 'land')
        assert {resource for _, _, resource, _, _ in world.patches(tournament, plot)} <= set(BASE_RESOURCES)
    # The cache must not mask the version boundary.
    plot = next(plot for plot in world_plots([]) if plot['country_code'] == 'US')
    before = world.layout(tournament, plot)
    tournament.state['resource_geography'] = 1
    assert before != world.layout(tournament, plot)


@pytest.mark.parametrize(('include_tin', 'four_country_count'), [(False, 58), (True, 50)])
def test_nuclear_dependencies_require_at_least_four_geographic_origins(include_tin, four_country_count):
    def raw_inputs(item):
        if item in RESOURCES:
            return {item}
        return set().union(*(raw_inputs(ingredient) for ingredient in RECIPES[item]['inputs']))

    # Derive the requirement from the recipe tree: changing a recipe as well as
    # changing an allocation must keep the four-origin guarantee true.
    direct = (raw_inputs('nuclear_missile') & set(RESOURCE_ORIGINS)) - {'sulfur'}
    # Sulfur can be supplied without a local deposit.
    assert direct == {'uranium_ore', 'beryllium', 'saltpeter', 'tantalum', 'copper', 'bauxite', 'latex', 'rare_earths'}
    requirements = (*direct, *(('tin',) if include_tin else ()))
    for count in range(1, 5):
        covers = [
            codes
            for codes in combinations(COUNTRIES, count)
            if all(set(codes) & set(RESOURCE_ORIGINS[resource]) for resource in requirements)
        ]
        assert len(covers) == (four_country_count if count == 4 else 0)


def test_new_production_buildings_stand_on_their_own_resource():
    plots = world_plots([])
    tournament = game(plots=plots)
    empty = SimpleNamespace(buildings=[])
    for item, building in BUILDINGS.items():
        resource = building['resource']
        if resource not in RESOURCE_RESEARCH_LEVELS:
            continue
        origins = RESOURCE_ORIGINS.get(resource, ('US',))
        plot = next(
            plot
            for plot in plots
            if plot['country_code'] in origins
            and plot['terrain'] == 'land'
            and resource in world.resources(tournament, plot)
        )
        cx, cy, *_ = next(patch for patch in world.patches(tournament, plot) if patch[2] == resource)
        assert world.validate_placement(tournament, plot, item, cx * 4, cy * 4, empty) == building['size']
        with pytest.raises(ValidationError, match='must stand'):
            world.validate_placement(tournament, plot, item, 0, 0, empty)


def test_sea_units_and_shipyards_use_their_proper_ground():
    land = {'id': 1, 'x': 0, 'y': 0, 'terrain': 'land', 'country_code': 'US'}
    sea = {'id': 2, 'x': 1, 'y': 0, 'terrain': 'sea', 'country_code': None}
    tournament = game(plots=[land, sea])
    empty = SimpleNamespace(buildings=[])
    assert world.validate_placement(tournament, land, 'shipyard', 0, 0, empty) == 3
    with pytest.raises(ValidationError, match='coastal'):
        world.validate_placement(game(plots=[land]), land, 'shipyard', 0, 0, empty)
    for item in [name for name, unit in UNITS.items() if unit['sea']] + ['sea_mines']:
        assert world.validate_placement(tournament, sea, item, 0, 0, empty)
        with pytest.raises(ValidationError, match='sea'):
            world.validate_placement(tournament, land, item, 0, 0, empty)


def test_public_resource_counts_match_tiles_without_generating_layout(monkeypatch):
    plots = world_plots([])
    tournament = game()
    examples = [
        next(p for p in plots if p['country_code'] == code and p['terrain'] == 'land') for code in ('US', 'IL', 'CA')
    ]
    expected = [dict(Counter(tile['resource'] for tile in world.layout(tournament, plot)[0])) for plot in examples]

    def forbidden(*args, **kwargs):
        pytest.fail('A world resource preview must not allocate full tile layouts.')

    monkeypatch.setattr(world, 'layout', forbidden)
    for plot, counts in zip(examples, expected, strict=True):
        assert world.resources(tournament, plot) == counts
        mutable = world.resources(tournament, plot)
        mutable.clear()
        assert world.resources(tournament, plot) == counts
