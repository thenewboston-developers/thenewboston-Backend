"""Deterministic tiles and persisted mutable plot contents, never tile arrays in Tournament.state."""

import hashlib
import math
import random
from functools import lru_cache
from types import MappingProxyType, SimpleNamespace

from rest_framework.exceptions import ValidationError

from . import combat, wording
from .countries import COUNTRIES, world_plots
from .models import PlotState
from .progression import RESOURCE_ORIGINS, URANIUM_PATCHES
from .rules import BASE_RESOURCES, BUILDINGS, DEFENSE_SIZES, FINITE, LAND, TILE_SIZE, TOWN, UNITS

# Ground named like water rather than like a field: "on rock", never "on a rock"
UNCOUNTED = {'forest', 'rock', 'grass', 'wilderness', 'water'}


def layout(tournament, plot):
    """Cache immutable generated terrain for this locked tournament snapshot only.

    Answers the plot's tiles and its supplies: what its ground holds of each resource found on it, by resource.
    """
    if not hasattr(tournament, '_tile_layouts'):
        tournament._tile_layouts = {}
    key = (
        tournament.state['world_seed'],
        plot['id'],
        plot.get('country_code'),
        plot['terrain'],
        tournament.state.get('resource_geography', 0),
    )
    if key not in tournament._tile_layouts:
        tiles, supplies = _generate_layout(tournament, plot)
        tournament._tile_layouts[key] = (
            tuple(MappingProxyType(tile) for tile in tiles),
            MappingProxyType({resource: MappingProxyType(supply) for resource, supply in supplies.items()}),
        )
    return tournament._tile_layouts[key]


@lru_cache(maxsize=64)
def geographic_deposits(seed):
    """Guaranteed deposits on geographic land, independent of participating countries.

    Uranium is drawn only here, exactly eight separate patches. Other scarce
    resources additionally use their country's normal random patch distribution.
    The first habitation cells and the two widespread-resource cells stay clear.
    """
    plots = world_plots([])
    deposits = {}
    for code, template in COUNTRIES.items():
        homes = [p['id'] for p in plots if p['country_code'] == code and p['terrain'] == 'land']
        reserved = {0, 14, 15} | ({1, 4, 5} if template['starting_size'] == 1 else set())
        locations = [(plot_id, index) for plot_id in homes for index in range(16) if index not in reserved]
        rng = random.Random(hashlib.sha256(f'{seed}:deposits:{code}'.encode()).hexdigest())
        rng.shuffle(locations)
        resources = [
            resource for resource, origins in RESOURCE_ORIGINS.items() if code in origins and resource != 'uranium_ore'
        ]
        resources.extend(['uranium_ore'] * URANIUM_PATCHES.get(code, 0))
        uranium_plots = set()
        for resource in resources:
            # Canada gets two independently usable plot supplies, never two patches
            # collapsed into the same plot's shared uranium supply.
            location = next(
                i
                for i, (plot_id, _) in enumerate(locations)
                if resource != 'uranium_ore' or plot_id not in uranium_plots
            )
            plot_id, index = locations.pop(location)
            deposits.setdefault(plot_id, {})[index] = resource
            if resource == 'uranium_ore':
                uranium_plots.add(plot_id)
    return deposits


def patches(tournament, plot):
    """Sixteen four-by-four patches, with one shared supply per plot/resource.

    Older tournaments retain their original deterministic terrain. New tournaments
    opt into the expanded geography at creation, so standing mines never move.
    """
    seed = int(hashlib.sha256(f'{tournament.state["world_seed"]}:{plot["id"]}'.encode()).hexdigest()[:16], 16)
    rng = random.Random(seed)
    code = plot.get('country_code')
    template = COUNTRIES.get(code)
    if template is None:
        template = {
            'terrain_shares': {r: 1 for r in BASE_RESOURCES if r != 'fish'},
            'richness': {r: [0.2, 1.2] for r in BASE_RESOURCES},
            'deposit_capacity': {r: 3000 for r in BASE_RESOURCES},
            'food': 'wheat',
        }
    expanded = tournament.state.get('resource_geography', 0) >= 1
    choices = [r for r in BASE_RESOURCES if r != 'fish']
    weights = [template['terrain_shares'][r] for r in choices]
    deposits = {}
    if expanded and plot['terrain'] != 'sea':
        scarce = [
            resource for resource, origins in RESOURCE_ORIGINS.items() if code in origins and resource != 'uranium_ore'
        ]
        choices.extend(scarce)
        weights.extend([0.04] * len(scarce))
        deposits = geographic_deposits(tournament.state['world_seed']).get(plot['id'], {})
    drawn = []
    for cy in range(4):
        for cx in range(4):
            if plot['terrain'] == 'sea':
                resource = 'fish'
            else:
                resource = rng.choices(choices, weights)[0]
                if expanded:
                    resource = {14: 'flint', 15: 'clay', **deposits}.get(cy * 4 + cx, resource)
                if cx == cy == 0 or (template.get('starting_size') == 1 and cx < 2 and cy < 2):
                    resource = 'wheat' if template.get('food') == 'wheat' else 'animal_hide'
            richness = rng.uniform(*template['richness'].get(resource, [0.2, 1.2]))
            capacity = template['deposit_capacity'].get(resource, 3000)
            drawn.append((cx, cy, resource, richness, int(capacity * richness)))
    return drawn


def terrains(plot):
    """The ground each resource lies in on this plot, by resource. Hides are found on frozen ground in a frozen
    country and in wilderness everywhere else."""
    terrain = {v['resource']: k for k, v in LAND.items()}
    template = COUNTRIES.get(plot.get('country_code')) or {}
    terrain['animal_hide'] = 'frozen' if template.get('frozen') else 'wilderness'
    return terrain


def ground_name(terrain):
    """A kind of ground as a sentence names it: "forest", "an oil field", "frozen ground"."""
    if terrain == 'frozen':
        return 'frozen ground'
    return wording.name(terrain) if terrain in UNCOUNTED else wording.a(terrain)


def _generate_layout(tournament, plot):
    terrain = terrains(plot)
    tiles, found = [], {}
    for cx, cy, resource, richness, amount in patches(tournament, plot):
        found.setdefault(resource, []).append((richness, amount))
        for dy in range(4):
            for dx in range(4):
                tiles.append({'x': cx * 4 + dx, 'y': cy * 4 + dy, 'terrain': terrain[resource], 'resource': resource})
    # A plot holds one amount of each resource, however many patches of its ground the resource lies in. Everything
    # that works the resource on the plot draws on that one amount. Only citizens of the country that holds the plot
    # are told how much it is.
    supplies = {
        resource: {
            'resource': resource,
            # How fast one level of a production building works it: richer ground gives more an hour
            'richness': sum(richness for richness, _ in drawn) / len(drawn),
            'capacity': sum(amount for _, amount in drawn),
            'renewable': resource not in FINITE,
            # Units an hour. More ground grows more back.
            'regrowth': sum(20 * richness for richness, _ in drawn),
        }
        for resource, drawn in found.items()
    }
    return tiles, supplies


@lru_cache(maxsize=16384)
def _resource_counts(seed, geography, plot_id, code, terrain):
    # World previews need sixteen patch draws, not 256 tile dictionaries per plot.
    # Cache only immutable inputs/results; callers receive their own small dict.
    tournament = SimpleNamespace(state={'world_seed': seed, 'resource_geography': geography})
    plot = {'id': plot_id, 'country_code': code, 'terrain': terrain}
    counts = {}
    for _, _, resource, _, _ in patches(tournament, plot):
        counts[resource] = counts.get(resource, 0) + 16
    return tuple(counts.items())


def resources(tournament, plot):
    """Public terrain counts without constructing tiles or revealing supply amounts."""
    return dict(
        _resource_counts(
            tournament.state['world_seed'],
            tournament.state.get('resource_geography', 0),
            plot['id'],
            plot.get('country_code'),
            plot['terrain'],
        )
    )


def supply(tournament, plot, resource):
    """What a plot's ground holds of a resource, or None where the resource is not found on the plot."""
    return layout(tournament, plot)[1].get(resource)


def contents(tournament, plot_id):
    row, _ = PlotState.objects.get_or_create(tournament=tournament, plot_id=plot_id)
    return row


def footprint(item):
    if item in BUILDINGS:
        return BUILDINGS[item]['size']
    return UNITS[item]['size'] if item in UNITS else DEFENSE_SIZES[item]


def validate_placement(tournament, plot, item, x, y, row, excluding=None):
    size = footprint(item)
    if type(x) is not int or type(y) is not int or not (0 <= x <= TILE_SIZE - size and 0 <= y <= TILE_SIZE - size):
        raise ValidationError('Choose tiles inside this plot.')
    sea = UNITS.get(item, {}).get('sea', False) or item in ('dock', 'sea_mines')
    if sea != (plot['terrain'] == 'sea'):
        raise ValidationError(
            'Ships, docks and sea mines need sea. Every other building, weapon and defense needs land.'
        )
    if BUILDINGS.get(item, {}).get('coast_only') and not any(
        p['terrain'] == 'sea' and max(abs(p['x'] - plot['x']), abs(p['y'] - plot['y'])) == 1
        for p in tournament.state.get('plots', [])
    ):
        raise ValidationError('A shipyard needs a coastal land plot.')
    for entity in row.buildings:
        if entity['id'] == excluding:
            continue
        if (
            x < entity['x'] + entity['size']
            and x + size > entity['x']
            and y < entity['y'] + entity['size']
            and y + size > entity['y']
        ):
            raise ValidationError('These tiles are already occupied or reserved.')
    covered = [t for t in layout(tournament, plot)[0] if t['x'] in range(x, x + size) and t['y'] in range(y, y + size)]
    if item == 'house' and any(t['resource'] in FINITE for t in covered):
        raise ValidationError('A permanent house cannot cover a mineral vein.')
    # A production building works the ground it stands on, so all of it stands on ground that holds its resource
    resource = BUILDINGS.get(item, {}).get('resource')
    if resource and any(t['resource'] != resource for t in covered):
        ground = ground_name(terrains(plot)[resource])
        raise ValidationError(f'{wording.a(item).capitalize()} must stand on {ground}.')
    return size


def founding_plots(plots, tribe):
    """The land a country's town stands on: its capital, then the rest of its home land outwards from there.

    The capital is chosen once, at kickoff, and kept with the country as `capital_id`. Until it is chosen, the home
    land plot nearest the middle of the home land comes first.
    """
    land = [
        p
        for p in plots
        if p['tribe_id'] == tribe['id'] and p['country_code'] == tribe['country_code'] and p['terrain'] == 'land'
    ]
    if not land:
        return []
    capital = next((p for p in land if p['id'] == tribe.get('capital_id')), None)
    if capital is None:
        x = sum(p['x'] for p in land) / len(land)
        y = sum(p['y'] for p in land) / len(land)
        capital = min(land, key=lambda p: math.hypot(p['x'] - x, p['y'] - y))
    return sorted(land, key=lambda p: (math.hypot(p['x'] - capital['x'], p['y'] - capital['y']), p['id']))


def town_sites(tournament, plot, row, size):
    """Free ground on this plot for a founding building `size` tiles wide, clear of mineral veins, as (x, y) corners
    in the order a settlement grows: outwards from the north-west corner, where every land plot has ground for homes.

    A site never straddles two of the plot's 4x4 cells, so houses stand four to a cell and a larger building has a
    cell of its own.
    """
    taken = {(t['x'], t['y']) for t in layout(tournament, plot)[0] if t['resource'] in FINITE}
    for entity in row.buildings:
        taken.update(
            (x, y)
            for x in range(entity['x'], entity['x'] + entity['size'])
            for y in range(entity['y'], entity['y'] + entity['size'])
        )
    corners = [cell + offset for cell in range(0, TILE_SIZE, 4) for offset in range(0, 4 - size + 1, size)]
    sites = [
        (x, y)
        for y in corners
        for x in corners
        if not any((x + dx, y + dy) in taken for dx in range(size) for dy in range(size))
    ]
    # Whole 4x4 cells fill one after another, the nearest to the corner first
    return sorted(
        sites, key=lambda site: (max(site[0] // 4, site[1] // 4), site[1] // 4, site[0] // 4, site[1], site[0])
    )


def holds_town(tournament, plot, row):
    """Whether this plot has clear ground for every one of a country's town buildings together."""
    standing = SimpleNamespace(buildings=list(row.buildings))
    for item in TOWN:
        size = footprint(item)
        sites = town_sites(tournament, plot, standing, size)
        if not sites:
            return False
        standing.buildings.append({'x': sites[0][0], 'y': sites[0][1], 'size': size})
    return True


def supply_for(tournament, plot, entity):
    """The supply a production building draws on: its plot's whole amount of the resource it makes. None for a
    building that makes nothing, and for one on a plot whose ground does not hold its resource."""
    resource = BUILDINGS.get(entity['item'], {}).get('resource')
    return supply(tournament, plot, resource) if resource else None


def public_building(tournament, plot, entity, row, own):
    from .services import _public_health

    result = {k: v for k, v in entity.items() if k not in ('fraction', 'last_at', 'target_id')}
    result.update(_public_health(tournament, entity, plot['tribe_id']))
    if entity['status'] == 'constructing':
        result.update(rate=0, capacity=100 * entity['level'], remaining_seconds=None)
        if not own:
            result.pop('stored', None)
            result.pop('target_id', None)
        return result
    source = supply_for(tournament, plot, entity)
    rate = 20 * entity['level'] * source['richness'] if source and combat.health(entity) != 0 else 0
    tribe = next((t for t in tournament.state['tribes'] if t['id'] == plot['tribe_id']), None)
    if tribe and tribe['hungry'] and source and source['resource'] not in ('wheat', 'fish'):
        rate *= 0.5
    result.update(rate=round(rate, 2), capacity=100 * entity['level'])
    if entity['item'] == 'uranium_mine':
        from . import uranium

        result.update(uranium.odds(entity, level=entity['level']))
        rate = 0
        result['rate'] = 0
    result['remaining_seconds'] = (
        round(row.supplies.get(source['resource'], source['capacity']) / rate * 3600)
        if source and not source['renewable'] and rate
        else None
    )
    if not own:
        result.pop('stored', None)
        result.pop('target_id', None)
    return result
