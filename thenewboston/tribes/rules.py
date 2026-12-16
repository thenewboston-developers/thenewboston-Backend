"""Country tournament rules. Suggested values are explicit and tuneable before kickoff."""

import math

from .progression import (
    BURNS,
    CATEGORIES,
    DEFENSE_CATEGORIES,
    FALLOUT_SHELTERS,
    INDUSTRIAL_BUILDINGS,
    RESEARCH_LEVELS,
    RESOURCE_ORIGINS,
    RESOURCE_RESEARCH_LEVELS,
    URANIUM_PATCHES,
    extend_catalog,
)

QUEUE_SECONDS = 86400
# The most things on the map that one order may name: to build, to call off, to move or to demolish at once
BULK_LIMIT = 100
TILE_SIZE = 16
# What a pack holds at level one. A citizen makes their own pack bigger with leather: each level after the first adds
# PACK_LEVEL_ROOM, and going up from a level costs PACK_UPGRADE once for each level the pack already has.
PACK_CAPACITY = 100
PACK_LEVEL_ROOM = 50
MAX_PACK_LEVEL = 5
PACK_UPGRADE = {'leather': 10}
FOOD = {'wheat', 'fish', 'bread', 'smoked_fish'}
MEALS = ('bread', 'smoked_fish')
FOOD_PER_MEMBER_DAY = 3
# What a new citizen costs, for each citizen the receiving country already has
IMMIGRATION_PER_MEMBER = 20
STARTING_FOOD_DAYS = 3
FINITE = {'iron_ore', 'coal', 'stone', 'oil'}
BASE_RESOURCES = ('timber', 'stone', 'iron_ore', 'coal', 'wheat', 'animal_hide', 'fish', 'oil')
RESOURCES = (*BASE_RESOURCES, *RESOURCE_RESEARCH_LEVELS)
FINITE |= set(RESOURCE_RESEARCH_LEVELS) - {'latex'}
LAND = {
    'forest': {'resource': 'timber', 'price': 100},
    'rock': {'resource': 'stone', 'price': 100},
    'iron_deposit': {'resource': 'iron_ore', 'price': 100},
    'coal_deposit': {'resource': 'coal', 'price': 100},
    'grass': {'resource': 'wheat', 'price': 100},
    'wilderness': {'resource': 'animal_hide', 'price': 100},
    'water': {'resource': 'fish', 'price': 100},
    'oil_field': {'resource': 'oil', 'price': 100},
    'frozen': {'resource': 'animal_hide', 'price': 100},
}
for _resource in RESOURCE_RESEARCH_LEVELS:
    LAND[f'{_resource}_deposit' if _resource != 'latex' else 'rubber_grove'] = {'resource': _resource, 'price': 100}

UNITS = {
    'battering_ram': {'damage': 8, 'range': 1, 'size': 2, 'sea': False},
    'scorpion': {'damage': 12, 'range': 2, 'size': 2, 'sea': False},
    'catapult': {'damage': 80, 'range': 2, 'size': 3, 'sea': False},
    'fire_thrower': {'damage': 120, 'range': 1, 'size': 2, 'sea': False},
    'trebuchet': {'damage': 200, 'range': 3, 'size': 3, 'sea': False},
    'bombard': {'damage': 400, 'range': 3, 'size': 3, 'sea': False},
    'war_galley': {'damage': 60, 'range': 2, 'size': 3, 'sea': True},
}
DEFENSES = {'barricade': 30, 'stone_wall': 100, 'fortress': 400}
# Tiles along each side. A barricade and a stone wall each fill a single tile, so ones laid on neighbouring tiles join
# into one line.
DEFENSE_SIZES = {'barricade': 1, 'stone_wall': 1, 'fortress': 2}
BUILDINGS = {
    'lumber_camp': {'resource': 'timber', 'size': 2},
    'iron_mine': {'resource': 'iron_ore', 'size': 2},
    'coal_mine': {'resource': 'coal', 'size': 2},
    'farm': {'resource': 'wheat', 'size': 3},
    'hunting_lodge': {'resource': 'animal_hide', 'size': 2},
    'quarry': {'resource': 'stone', 'size': 2},
    'dock': {'resource': 'fish', 'size': 3},
    'oil_well': {'resource': 'oil', 'size': 2},
    'furnace': {'resource': None, 'size': 2},
    'workshop': {'resource': None, 'size': 3},
    'warehouse': {'resource': None, 'size': 3},
    'food_store': {'resource': None, 'size': 3},
    'treasury': {'resource': None, 'size': 2},
    'shipping_depot': {'resource': None, 'size': 2},
    # Two tiles wide, like the treasury and the shipping depot: the four stand together on one of a plot's 4x4 cells,
    # so a town needs no more clear ground than it did before the marketplace and the town hall were added
    'marketplace': {'resource': None, 'size': 2},
    'town_hall': {'resource': None, 'size': 2},
    'house': {'resource': None, 'size': 2},
    # Its wagons bring in what the production buildings near it make, so nobody has to collect from them
    'wagon_yard': {'resource': None, 'size': 2},
}
MAX_BUILDING_LEVEL = 5
# From this `resource_geography` on, a plot's ground lies in natural stretches (a forest, a ridge of rock, a meadow)
# instead of sixteen square patches, and a production building works the tiles within its reach.
NATURAL_GROUND = 2
# How far a production building works the ground around it, in tiles from its walls. A two-by-two lumber camp fells
# the forest it stands on and one tile around it: sixteen tiles when all of them are forest that nothing else stands
# on or works.
WORK_REACH = 1
# What one worked tile gives an hour to a level-one building, on ground of richness 1. Sixteen tiles give what a
# building made before tiles counted, and what sixteen tiles of forest, grass or wilderness grow back in the hour.
TILE_YIELD = 1.25
# How far a wagon yard's wagons go for goods, in tiles from its walls: this far at level one, and a tile further at
# each level after it. They cross onto the country's neighbouring plots, so a yard near the shore serves the docks.
HAUL_REACH = 3
# Where iron ingots and tools are made. A country has at most one of each.
FACILITIES = ('furnace', 'workshop')
# The buildings whose level sets how fast the work that needs them goes: what takes a level-one furnace three minutes
# takes a level-two one half of that and a level-five one a fifth, as a production building makes as much again at
# each level. The workshop speeds up its tools, and the weapons and the fortress that need it, built on their own tiles.
FASTER_BY_LEVEL = ('furnace', 'workshop')
# What stands on every country's capital from kickoff, beside its houses. A country has exactly one of each: none of
# them can be built or demolished. The warehouse and the food store keep its goods and the treasury its TNB. Goods
# leave for another country from the shipping depot, the world's market is traded at the marketplace, and the town
# hall is where the country votes and decides who joins it. The last three are places to go to: the rules they open
# are the same wherever a request comes from.
TOWN = ('warehouse', 'food_store', 'treasury', 'shipping_depot', 'marketplace', 'town_hall')
# The town buildings that stay as they were founded: they have a single level
UNLEVELLED = ('treasury', 'shipping_depot', 'marketplace', 'town_hall')
# All of a country's room for goods is in its warehouse (materials and tools) and its food store (food). Each level
# of the building holds this much. The first level of a food store holds more in a country that began with many
# citizens: see store_capacity.
STORE_ROOM = {'warehouse': 10_000, 'food_store': 5_000}
FOOD_ROOM_PER_FOUNDER = 15
RECIPES = {
    'lumber': {'inputs': {'timber': 2}, 'seconds': 120, 'facility': None},
    'iron_ingot': {'inputs': {'iron_ore': 2, 'coal': 1}, 'seconds': 180, 'facility': 'furnace'},
    'leather': {'inputs': {'animal_hide': 2}, 'seconds': 120, 'facility': None},
    'stone_block': {'inputs': {'stone': 2}, 'seconds': 120, 'facility': None},
    'pickaxe': {'inputs': {'iron_ingot': 3, 'lumber': 2}, 'seconds': 1800, 'facility': 'workshop'},
    'axe': {'inputs': {'iron_ingot': 2, 'lumber': 2}, 'seconds': 1800, 'facility': 'workshop'},
    'bread': {'inputs': {'wheat': 4}, 'seconds': 180, 'facility': None},
    'smoked_fish': {'inputs': {'fish': 4}, 'seconds': 180, 'facility': None},
    'battering_ram': {'inputs': {'lumber': 6, 'iron_ingot': 1}, 'seconds': 600, 'facility': None},
    'scorpion': {'inputs': {'lumber': 4, 'leather': 2}, 'seconds': 1200, 'facility': None},
    'catapult': {'inputs': {'lumber': 20, 'iron_ingot': 10}, 'seconds': 7200, 'facility': 'workshop'},
    'fire_thrower': {'inputs': {'lumber': 10, 'iron_ingot': 5, 'oil': 10}, 'seconds': 5400, 'facility': 'workshop'},
    'trebuchet': {'inputs': {'lumber': 40, 'iron_ingot': 20, 'leather': 10}, 'seconds': 14400, 'facility': 'workshop'},
    'bombard': {'inputs': {'iron_ingot': 40, 'coal': 20, 'oil': 10}, 'seconds': 21600, 'facility': 'workshop'},
    'war_galley': {'inputs': {'lumber': 30, 'iron_ingot': 10, 'oil': 5}, 'seconds': 7200, 'facility': 'workshop'},
    'barricade': {'inputs': {'lumber': 5}, 'seconds': 2400, 'facility': None},
    'stone_wall': {'inputs': {'stone_block': 10}, 'seconds': 7200, 'facility': None},
    'fortress': {'inputs': {'stone_block': 40, 'iron_ingot': 10}, 'seconds': 28800, 'facility': 'workshop'},
}
for _building in BUILDINGS:
    RECIPES[_building] = {'inputs': {'timber': 20, 'stone': 20}, 'seconds': 3600, 'facility': None}
LEGACY_RECIPES = frozenset(RECIPES)
extend_catalog(BUILDINGS, RECIPES, UNITS, DEFENSES, DEFENSE_SIZES)
FACILITIES = (*FACILITIES, *INDUSTRIAL_BUILDINGS, 'school')
FASTER_BY_LEVEL = (*FASTER_BY_LEVEL, *INDUSTRIAL_BUILDINGS)
# What stands on a tile is built on that tile. Everything else a recipe makes is goods, crafted into a pack or store.
PLACED = (*BUILDINGS, *UNITS, *DEFENSES)
CRAFTED = [item for item in RECIPES if item not in PLACED]
TRADE_ITEMS = [*RESOURCES, *CRAFTED]
# What each furnace, workshop and plant can be told to keep making by itself: the goods that are crafted at it. The
# factory grew out of the workshop and makes the workshop's goods as well.
STANDING_ORDERS = {
    facility: tuple(item for item in CRAFTED if RECIPES[item]['facility'] == facility) for facility in FACILITIES
}
STANDING_ORDERS['factory'] = (*STANDING_ORDERS['workshop'], *STANDING_ORDERS['factory'])
STANDING_ORDERS = {facility: items for facility, items in STANDING_ORDERS.items() if items}
ITEMS = list(dict.fromkeys([*RESOURCES, *RECIPES]))
# The job board: how many kinds of goods one job asks for, how many open jobs one player may have posted, and how
# long a job's name may be
CONTRACT_LINES = 5
CONTRACT_LIMIT = 20
CONTRACT_TITLE = 60
REACTIONS = ['👍', '👎', '❤️', '😂', '😮', '😢', '🔥', '🎉', '🤝', '⚔️', '🛡️', '👀']
# A message can show this many pictures, and a conversation can keep this many of its messages pinned
MAX_MESSAGE_IMAGES = 10
MAX_PINNED_MESSAGES = 10
OPENING_STOCK = {
    item: (100, 2 if item not in ('oil', 'iron_ore') else 4) for item in (*BASE_RESOURCES, 'flint', 'clay')
}


def distance(a, b):
    return max(abs(a['x'] - b['x']), abs(a['y'] - b['y']))


def work_area(size):
    """How many tiles lie within a production building's reach, the ones it stands on included."""
    return (size + 2 * WORK_REACH) ** 2


def haul_reach(level=1):
    """How many tiles from its walls a wagon yard of this level collects."""
    return HAUL_REACH + level - 1


def store_for(item):
    """The country building that keeps an item: the food store for food, the warehouse for everything else."""
    return 'food_store' if item in FOOD else 'warehouse'


def work_seconds(item, level=1):
    """How long making one of an item takes, when the building it needs has this level."""
    recipe = RECIPES[item]
    if recipe['facility'] in FASTER_BY_LEVEL:
        return math.ceil(recipe['seconds'] / level)
    return recipe['seconds']


def store_capacity(store, level, founders=0):
    """How much a warehouse or food store of this level holds, in a country that began with `founders` citizens."""
    first = max(STORE_ROOM[store], founders * FOOD_ROOM_PER_FOUNDER) if store == 'food_store' else STORE_ROOM[store]
    return first + STORE_ROOM[store] * (level - 1)


def pack_capacity(level=1):
    """How much a pack of this level holds."""
    return PACK_CAPACITY + PACK_LEVEL_ROOM * (level - 1)


def pack_upgrade_cost(level):
    """What it takes to raise a pack from this level to the next."""
    return {item: amount * level for item, amount in PACK_UPGRADE.items()}


def catalog(balance=None):
    from .countries import COUNTRIES

    return {
        'land': LAND,
        'recipes': RECIPES,
        'units': UNITS,
        'defenses': DEFENSES,
        'defense_sizes': DEFENSE_SIZES,
        'defense_categories': DEFENSE_CATEGORIES,
        'burns': sorted(BURNS),
        'fallout_shelters': sorted(FALLOUT_SHELTERS),
        'categories': list(CATEGORIES),
        'research_levels': list(RESEARCH_LEVELS),
        'resource_research_levels': {item: RESOURCE_RESEARCH_LEVELS.get(item, 0) for item in RESOURCES},
        'resource_origins': RESOURCE_ORIGINS,
        'uranium_patches': URANIUM_PATCHES,
        'buildings': BUILDINGS,
        'facilities': list(FACILITIES),
        # The buildings that can be told to keep making one of their goods, and what each of them makes
        'standing_orders': {facility: list(items) for facility, items in STANDING_ORDERS.items()},
        'work_reach': WORK_REACH,
        'tile_yield': TILE_YIELD,
        'haul_reach': HAUL_REACH,
        'faster_by_level': list(FASTER_BY_LEVEL),
        'town': list(TOWN),
        'unlevelled': list(UNLEVELLED),
        'store_room': STORE_ROOM,
        'food_room_per_founder': FOOD_ROOM_PER_FOUNDER,
        'items': ITEMS,
        'trade_items': TRADE_ITEMS,
        # Weapons are sold where they stand. A defense never leaves the tile it was built on, so it is not sold.
        'market_items': [*TRADE_ITEMS, *UNITS],
        'contracts': {'max_lines': CONTRACT_LINES, 'max_open': CONTRACT_LIMIT, 'title_length': CONTRACT_TITLE},
        'queue_seconds': QUEUE_SECONDS,
        'bulk_limit': BULK_LIMIT,
        'tile_size': TILE_SIZE,
        'max_building_level': MAX_BUILDING_LEVEL,
        'food_items': sorted(FOOD),
        'pack_capacity': PACK_CAPACITY,
        'pack_level_room': PACK_LEVEL_ROOM,
        'max_pack_level': MAX_PACK_LEVEL,
        'pack_upgrade': PACK_UPGRADE,
        'currency': 'TNB',
        'gather_rate': 10,
        'reactions': REACTIONS,
        'message_images': MAX_MESSAGE_IMAGES,
        'pinned_messages': MAX_PINNED_MESSAGES,
        'countries': [{'code': code, 'name': row['name']} for code, row in COUNTRIES.items()],
        'immigration_per_member': IMMIGRATION_PER_MEMBER,
        'food_per_member_day': FOOD_PER_MEMBER_DAY,
        'range_unit': 'plots',
        'attack_seconds_per_plot': 7200,
        'balance': balance or {},
    }


def resolve_battle(tribes, units, plots):
    """Largest-remainder apportionment keeps every point of damage conserved."""
    rows = {
        t['id']: {
            'tribe_id': t['id'],
            'name': t['name'],
            'outgoing': 0,
            'incoming': 0,
            'raw_incoming': 0,
            'blocked': 0,
            'defense': 0,
            'score': 0,
            'attacks': [],
        }
        for t in tribes
    }
    locations = {p['id']: p for p in plots}
    attacks = []
    for unit in units:
        if unit['item'] in DEFENSES:
            rows[unit['tribe_id']]['defense'] += DEFENSES[unit['item']] * unit['quantity']
            continue
        target = unit.get('target_id')
        origin = locations.get(unit['plot_id'])
        if target not in rows or target == unit['tribe_id'] or not origin:
            continue
        if not any(p['tribe_id'] == target and distance(origin, p) <= UNITS[unit['item']]['range'] for p in plots):
            continue
        attack = {
            'unit_id': unit['id'],
            'tribe_id': unit['tribe_id'],
            'target_id': target,
            'controller_id': unit['controller_id'],
            'raw_damage': unit['quantity'] * UNITS[unit['item']]['damage'],
            'effective_damage': 0,
        }
        rows[target]['raw_incoming'] += attack['raw_damage']
        attacks.append(attack)
    for target, row in rows.items():
        incoming = [a for a in attacks if a['target_id'] == target]
        raw = row['raw_incoming']
        effective = max(0, raw - row['defense'])
        row['incoming'], row['blocked'] = effective, raw - effective
        allocated = 0
        for attack in incoming:
            attack['effective_damage'] = attack['raw_damage'] * effective // raw
            allocated += attack['effective_damage']
        order = sorted(incoming, key=lambda a: (-(a['raw_damage'] * effective % raw), a['unit_id']))
        for attack in order[: effective - allocated]:
            attack['effective_damage'] += 1
        for attack in incoming:
            rows[attack['tribe_id']]['outgoing'] += attack['effective_damage']
            row['attacks'].append(attack)
    for row in rows.values():
        row['score'] = row['outgoing'] - row['incoming']
    standings = sorted(rows.values(), key=lambda r: (-r['score'], r['tribe_id']))
    previous, rank = None, 0
    for index, row in enumerate(standings, 1):
        if row['score'] != previous:
            rank = index
        row['rank'], previous = rank, row['score']
    return {'standings': standings, 'attacks': attacks}
