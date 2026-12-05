"""Deterministic tiles and persisted mutable plot contents, never tile arrays in Tournament.state."""

import hashlib
import math
import random
from types import MappingProxyType, SimpleNamespace

from rest_framework.exceptions import ValidationError

from .countries import COUNTRIES
from .models import PlotState
from .rules import BUILDINGS, DEFENSE_SIZES, FINITE, LAND, RESOURCES, TILE_SIZE, TOWN, UNITS


def layout(tournament, plot):
    """Cache immutable generated terrain for this locked tournament snapshot only."""
    if not hasattr(tournament, '_tile_layouts'):
        tournament._tile_layouts = {}
    key = (tournament.state['world_seed'], plot['id'], plot.get('country_code'), plot['terrain'])
    if key not in tournament._tile_layouts:
        tiles, veins = _generate_layout(tournament, plot)
        tournament._tile_layouts[key] = (
            tuple(MappingProxyType(tile) for tile in tiles),
            MappingProxyType({vein_id: MappingProxyType(vein) for vein_id, vein in veins.items()}),
        )
    return tournament._tile_layouts[key]


def _generate_layout(tournament, plot):
    seed = int(hashlib.sha256(f'{tournament.state["world_seed"]}:{plot["id"]}'.encode()).hexdigest()[:16], 16)
    rng = random.Random(seed)
    template = COUNTRIES.get(plot.get('country_code'))
    if template is None:
        template = {
            'terrain_shares': {r: 1 for r in RESOURCES if r != 'fish'},
            'richness': {r: [0.2, 1.2] for r in RESOURCES},
            'deposit_capacity': {r: 3000 for r in RESOURCES},
            'food': 'wheat',
        }
    tiles, veins = [], {}
    terrain = {v['resource']: k for k, v in LAND.items()}
    terrain['animal_hide'] = 'frozen' if template.get('frozen') else 'wilderness'
    # Each 4x4 cell is one shared vein. Only citizens of the country that holds the plot are told how rich it is.
    for cy in range(4):
        for cx in range(4):
            if plot['terrain'] == 'sea':
                resource = 'fish'
            else:
                choices = [r for r in RESOURCES if r != 'fish']
                weights = [template['terrain_shares'][r] for r in choices]
                resource = rng.choices(choices, weights)[0]
                if cx == cy == 0:
                    # Every land plot has renewable terrain suitable for homes.
                    resource = 'wheat' if template.get('food') == 'wheat' else 'animal_hide'
            vein_id = f'{cx}:{cy}'
            richness = rng.uniform(*template['richness'][resource])
            amount = int(template['deposit_capacity'][resource] * richness)
            veins[vein_id] = {
                'id': vein_id,
                'resource': resource,
                'richness': richness,
                'capacity': amount,
                'renewable': resource not in FINITE,
                'regrowth': 20 * richness,
            }
            for dy in range(4):
                for dx in range(4):
                    tiles.append({'x': cx * 4 + dx, 'y': cy * 4 + dy, 'terrain': terrain[resource], 'vein_id': vein_id})
    # Low-yield ground still has a bounded shared deposit. Placing several mines
    # away from visible ore must not manufacture infinite minerals.
    for resource in RESOURCES:
        key = f'trace:{resource}'
        veins[key] = {
            'id': key,
            'resource': resource,
            'richness': 0.1,
            'capacity': 100,
            'renewable': resource not in FINITE,
            'regrowth': 2,
        }
    return tiles, veins


def resources(tournament, plot):
    """Count a plot's tiles by the resource they hold. Terrain is public; deposits are told to the holder alone."""
    tiles, veins = layout(tournament, plot)
    counts = {}
    for tile in tiles:
        resource = veins[tile['vein_id']]['resource']
        counts[resource] = counts.get(resource, 0) + 1
    return counts


def gather_deposit(tournament, plot, resource):
    """The visible deposit used when a gather names a plot without choosing a tile."""
    return next(
        (
            vein
            for key, vein in layout(tournament, plot)[1].items()
            if not key.startswith('trace:') and vein['resource'] == resource
        ),
        None,
    )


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
    sea = item == 'war_galley' or item == 'dock'
    if sea != (plot['terrain'] == 'sea'):
        raise ValidationError('Docks and war galleys need sea. Every other building, weapon and defense needs land.')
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
    tiles, veins = layout(tournament, plot)
    if item == 'house' and any(
        t['x'] in range(x, x + size) and t['y'] in range(y, y + size) and veins[t['vein_id']]['resource'] in FINITE
        for t in tiles
    ):
        raise ValidationError('A permanent house cannot cover a mineral vein.')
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
    tiles, veins = layout(tournament, plot)
    taken = {(t['x'], t['y']) for t in tiles if veins[t['vein_id']]['resource'] in FINITE}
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


def deposit_for(tournament, plot, entity):
    resource = BUILDINGS.get(entity['item'], {}).get('resource')
    if not resource:
        return None
    tiles, veins = layout(tournament, plot)
    near = {
        t['vein_id']
        for t in tiles
        if entity['x'] - 1 <= t['x'] <= entity['x'] + entity['size']
        and entity['y'] - 1 <= t['y'] <= entity['y'] + entity['size']
    }
    return max(
        (v for k, v in veins.items() if k in near and v['resource'] == resource),
        key=lambda v: v['richness'],
        default=veins[f'trace:{resource}'],
    )


def public_building(tournament, plot, entity, row, own):
    result = {k: v for k, v in entity.items() if k not in ('fraction', 'last_at')}
    if entity['status'] == 'constructing':
        result.update(rate=0, capacity=100 * entity['level'], remaining_seconds=None)
        if not own:
            result.pop('stored', None)
            result.pop('target_id', None)
        return result
    deposit = deposit_for(tournament, plot, entity)
    rate = (
        20 * entity['level'] * (deposit['richness'] if deposit else 0.1)
        if BUILDINGS.get(entity['item'], {}).get('resource')
        else 0
    )
    tribe = next((t for t in tournament.state['tribes'] if t['id'] == plot['tribe_id']), None)
    resource = BUILDINGS.get(entity['item'], {}).get('resource')
    if tribe and tribe['hungry'] and resource not in ('wheat', 'fish'):
        rate *= 0.5
    result.update(rate=round(rate, 2), capacity=100 * entity['level'])
    result['remaining_seconds'] = (
        round(row.deposits.get(deposit['id'], deposit['capacity']) / rate * 3600)
        if deposit and not deposit['renewable'] and rate
        else None
    )
    if not own:
        result.pop('stored', None)
        result.pop('target_id', None)
    return result
