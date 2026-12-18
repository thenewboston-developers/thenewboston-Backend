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
from .rules import (
    BASE_RESOURCES,
    BUILDINGS,
    DEFENSE_SIZES,
    FINITE,
    LAND,
    NATURAL_GROUND,
    TILE_SIZE,
    TILE_YIELD,
    TOWN,
    UNITS,
    WORK_REACH,
    haul_reach,
    work_area,
)

# Ground named like water rather than like a field: "on rock", never "on a rock"
UNCOUNTED = {'forest', 'rock', 'grass', 'wilderness', 'water'}
# The plot's sixteen four-by-four cells in an order that only ever steps to a neighbouring cell, starting with the four
# in the home corner. Ground of one kind laid along it lies in one piece.
CELL_PATH = (
    (0, 0),
    (1, 0),
    (1, 1),
    (0, 1),
    (0, 2),
    (0, 3),
    (1, 3),
    (1, 2),
    (2, 2),
    (2, 3),
    (3, 3),
    (3, 2),
    (3, 1),
    (2, 1),
    (2, 0),
    (3, 0),
)
# How far the edge between two stretches of ground wanders, in tiles. Under a tile and a half, so the middle four
# tiles of every cell keep the cell's own ground: whatever a plot holds always has room for the building that works it.
EDGE_WANDER = 1.4
# Ground whose building is wider than two tiles keeps its cells whole, so a farm always fits on a field
BROAD = frozenset(row['resource'] for row in BUILDINGS.values() if row['resource'] and row['size'] > 2)


def natural(tournament):
    """Whether this tournament's ground lies in natural stretches that production buildings work tile by tile."""
    return tournament.state.get('resource_geography', 0) >= NATURAL_GROUND


def layout(tournament, plot):
    """Keep each immutable terrain layout stable throughout the tournament snapshot.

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
        tournament._tile_layouts[key] = _immutable_layout(*key)
    return tournament._tile_layouts[key]


@lru_cache(maxsize=128)
def _immutable_layout(seed, plot_id, code, terrain, geography):
    # A member previews every home plot on every poll. Reuse only deterministic tiles and initial
    # capacities. Current amounts, buildings, ownership and worked tiles belong to the snapshot.
    tournament = SimpleNamespace(state={'world_seed': seed, 'resource_geography': geography})
    plot = {'id': plot_id, 'country_code': code, 'terrain': terrain}
    tiles, supplies = _generate_layout(tournament, plot)
    return (
        tuple(MappingProxyType(tile) for tile in tiles),
        MappingProxyType({resource: MappingProxyType(supply) for resource, supply in supplies.items()}),
    )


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


def _natural_ground(tournament, plot, drawn):
    """The resource every tile of a land plot holds, row by row, where the ground lies in natural stretches.

    The plot holds the same sixteen cells of ground as `patches` drew, so it has the same amount of everything. They
    are laid out so that each kind of ground is one stretch: a forest, a ridge of rock, a meadow. The homestead
    cells in the north-west corner stay where they are and stay whole, and the country's food ground runs on from
    them. The edge between two stretches wanders by a tile. Minerals never creep onto open ground, so every cell of
    forest, grass or wilderness can still be built on all over, and nothing creeps onto a field, so a farm fits on it.
    """
    seed = hashlib.sha256(f'{tournament.state["world_seed"]}:ground:{plot["id"]}'.encode()).hexdigest()
    rng = random.Random(seed)
    template = COUNTRIES.get(plot.get('country_code')) or {}
    path = CELL_PATH if rng.random() < 0.5 else tuple((y, x) for x, y in CELL_PATH)
    homestead = path[: 4 if template.get('starting_size') == 1 else 1]
    by_cell = {(cx, cy): resource for cx, cy, resource, _, _ in drawn}
    rest = [by_cell[cell] for cell in sorted(by_cell) if cell not in homestead]
    kinds = sorted(set(rest))
    rng.shuffle(kinds)
    # The ground the town stands on runs on past the homestead
    kinds.sort(key=lambda resource: resource != by_cell[homestead[0]])
    cells = {cell: by_cell[cell] for cell in homestead}
    cells.update(zip(path[len(homestead) :], (kind for kind in kinds for _ in range(rest.count(kind)))))
    # A gentle push on every tile, set at the corners of the cells and blended between them
    push = [[(rng.uniform(-1, 1), rng.uniform(-1, 1)) for _ in range(5)] for _ in range(5)]
    grid = []
    for y in range(TILE_SIZE):
        for x in range(TILE_SIZE):
            own = cells[x // 4, y // 4]
            found = own
            if (x // 4, y // 4) not in homestead and own not in BROAD:
                fx, fy = (x + 0.5) / 4, (y + 0.5) / 4
                ix, iy = min(3, int(fx)), min(3, int(fy))
                tx, ty = fx - ix, fy - iy
                dx, dy = (
                    (push[iy][ix][k] * (1 - tx) + push[iy][ix + 1][k] * tx) * (1 - ty)
                    + (push[iy + 1][ix][k] * (1 - tx) + push[iy + 1][ix + 1][k] * tx) * ty
                    for k in (0, 1)
                )
                cx = min(3, max(0, int((x + 0.5 + dx * EDGE_WANDER) // 4)))
                cy = min(3, max(0, int((y + 0.5 + dy * EDGE_WANDER) // 4)))
                found = cells[cx, cy]
                if found in FINITE and own not in FINITE:
                    found = own
            grid.append(found)
    # A tile cut off from the rest of its kind joins the ground around it: one that crept away goes back to the ground
    # of its own cell, and a corner left behind when its neighbours were overgrown is overgrown as well
    alone = True
    while alone:
        alone = [
            (x, y)
            for y in range(TILE_SIZE)
            for x in range(TILE_SIZE)
            if not any(
                0 <= x + dx < TILE_SIZE
                and 0 <= y + dy < TILE_SIZE
                and grid[(y + dy) * TILE_SIZE + x + dx] == grid[y * TILE_SIZE + x]
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))
            )
        ]
        for x, y in alone:
            own = cells[x // 4, y // 4]
            inwards = x + (1 if x % 4 == 0 else -1)
            grid[y * TILE_SIZE + x] = own if grid[y * TILE_SIZE + x] != own else grid[y * TILE_SIZE + inwards]
    return grid


def _generate_layout(tournament, plot):
    terrain = terrains(plot)
    tiles, found = [], {}
    drawn = patches(tournament, plot)
    for cx, cy, resource, richness, amount in drawn:
        found.setdefault(resource, []).append((richness, amount))
    if natural(tournament) and plot['terrain'] != 'sea':
        grid = _natural_ground(tournament, plot, drawn)
        tiles = [
            {'x': x, 'y': y, 'terrain': terrain[grid[y * TILE_SIZE + x]], 'resource': grid[y * TILE_SIZE + x]}
            for y in range(TILE_SIZE)
            for x in range(TILE_SIZE)
        ]
    else:
        for cx, cy, resource, _, _ in drawn:
            for dy in range(4):
                for dx in range(4):
                    tiles.append(
                        {'x': cx * 4 + dx, 'y': cy * 4 + dy, 'terrain': terrain[resource], 'resource': resource}
                    )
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
    drawn = patches(tournament, plot)
    if natural(tournament) and terrain != 'sea':
        # The edges between stretches of ground wander, so the tiles are counted one by one
        for resource in _natural_ground(tournament, plot, drawn):
            counts[resource] = counts.get(resource, 0) + 1
        # In the order the plot's supplies are listed
        return tuple((resource, counts[resource]) for resource in dict.fromkeys(row[2] for row in drawn))
    for _, _, resource, _, _ in drawn:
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


def ground(tournament, plot):
    """The resource each tile of a plot holds, row by row: tile (x, y) is at `y * TILE_SIZE + x`."""
    if not hasattr(tournament, '_ground'):
        tournament._ground = {}
    tiles = layout(tournament, plot)[0]
    key = id(tiles)
    if key not in tournament._ground:
        grid = [None] * (TILE_SIZE * TILE_SIZE)
        for tile in tiles:
            grid[tile['y'] * TILE_SIZE + tile['x']] = tile['resource']
        tournament._ground[key] = (tiles, tuple(grid))
    return tournament._ground[key][1]


def reach(entity, distance=WORK_REACH):
    """The tiles within `distance` of a building's walls that lie on its plot, the ones it stands on included."""
    return [
        (x, y)
        for y in range(max(0, entity['y'] - distance), min(TILE_SIZE, entity['y'] + entity['size'] + distance))
        for x in range(max(0, entity['x'] - distance), min(TILE_SIZE, entity['x'] + entity['size'] + distance))
    ]


def worked(tournament, plot, row):
    """The tiles every production building on a plot works, by building, where the ground lies in natural stretches.

    A production building works the tiles of its own ground within its reach. A tile that something else stands on
    is covered and gives nothing, and a tile is worked by one building only: the one that was founded first. A
    building's own site is staked out from the moment it is queued.
    """
    if not hasattr(tournament, '_worked'):
        tournament._worked = {}
    grid = ground(tournament, plot)
    signature = (id(grid), *((e['id'], e['item'], e['x'], e['y'], e['size']) for e in row.buildings))
    cached = tournament._worked.get(plot['id'])
    if cached and cached[0] == signature:
        return cached[1]
    covered = {}
    for entity in row.buildings:
        for x, y in reach(entity, 0):
            covered[x, y] = entity['id']
    taken, result = set(), {}
    for entity in sorted(row.buildings, key=lambda e: e['id']):
        resource = BUILDINGS.get(entity['item'], {}).get('resource')
        if not resource:
            continue
        tiles = [
            tile
            for tile in reach(entity)
            if grid[tile[1] * TILE_SIZE + tile[0]] == resource
            and covered.get(tile, entity['id']) == entity['id']
            and tile not in taken
        ]
        taken.update(tiles)
        result[entity['id']] = tiles
    tournament._worked[plot['id']] = (signature, result)
    return result


def pace(tournament, plot, row, entity, source):
    """What a finished production building makes an hour from its plot's supply, before hunger slows it.

    Where the ground lies in natural stretches that is so much for every tile it works. In tournaments that began
    before then it is the same wherever on its ground the building stands.
    """
    if natural(tournament):
        tiles = len(worked(tournament, plot, row).get(entity['id'], ()))
        return tiles * TILE_YIELD * entity['level'] * source['richness']
    return 20 * entity['level'] * source['richness']


def haul_area(plot, yard):
    """The ground a wagon yard's wagons cover, in tiles counted across the whole world: (west, north, east, south),
    the last two just outside it."""
    distance = haul_reach(yard['level'])
    x, y = plot['x'] * TILE_SIZE + yard['x'], plot['y'] * TILE_SIZE + yard['y']
    return (x - distance, y - distance, x + yard['size'] + distance, y + yard['size'] + distance)


def within(area, plot, entity):
    """Whether any tile of something standing on a plot lies inside an area of the world."""
    x, y = plot['x'] * TILE_SIZE + entity['x'], plot['y'] * TILE_SIZE + entity['y']
    return x < area[2] and x + entity['size'] > area[0] and y < area[3] and y + entity['size'] > area[1]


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


def town_sites(tournament, plot, row, size, *, on_veins=False):
    """Free ground on this plot for a founding building `size` tiles wide, clear of mineral veins, as (x, y) corners
    in the order a settlement grows: outwards from the north-west corner, where every land plot has ground for homes.

    A site never straddles two of the plot's 4x4 cells, so houses stand four to a cell and a larger building has a
    cell of its own. With `on_veins`, ground that holds a mineral counts as free as well: the last resort for a
    building a country cannot be without.
    """
    taken = set() if on_veins else {(t['x'], t['y']) for t in layout(tournament, plot)[0] if t['resource'] in FINITE}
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

    # Standing work is the business of the country that set it: its own citizens are told about it with the plot
    result = {k: v for k, v in entity.items() if k not in ('fraction', 'last_at', 'target_id', 'order')}
    result.update(_public_health(tournament, entity, plot['tribe_id']))
    if supply_for(tournament, plot, entity) and natural(tournament):
        # The tiles of its ground the building works, of the tiles within its reach. A site that is still being built
        # has staked its tiles out already.
        tiles = worked(tournament, plot, row).get(entity['id'], ())
        result.update(worked=len(tiles), work_area=work_area(entity['size']), tiles=[list(tile) for tile in tiles])
    if entity['status'] == 'constructing':
        result.update(rate=0, capacity=100 * entity['level'], remaining_seconds=None)
        if not own:
            result.pop('stored', None)
            result.pop('target_id', None)
        return result
    source = supply_for(tournament, plot, entity)
    rate = pace(tournament, plot, row, entity, source) if source and combat.health(entity) != 0 else 0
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
