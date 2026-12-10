"""Era progression and selective game deposits for Tribes.

Levels 0..6 mean Start, School 1..3 and University 1..3. These fictional recipes
and geographic allocations are balance rules, not real-world manufacturing data.
"""

RESEARCH_LEVELS = ('Start', 'School 1', 'School 2', 'School 3', 'University 1', 'University 2', 'University 3')
CATEGORIES = ('ground', 'artillery', 'sea', 'air', 'missile')
RESOURCE_RESEARCH_LEVELS = {
    'flint': 0,
    'clay': 0,
    'copper': 1,
    'tin': 1,
    'saltpeter': 3,
    'sulfur': 3,
    'latex': 4,
    'bauxite': 4,
    'rare_earths': 5,
    'tantalum': 5,
    'beryllium': 6,
    'uranium_ore': 6,
}
RESOURCE_ORIGINS = {
    'copper': ('US', 'CN', 'PH', 'RU', 'CL', 'CD', 'KZ'),
    'tin': ('GB', 'NG', 'RU', 'CD', 'EG'),
    'saltpeter': ('IN', 'CN', 'CL'),
    'sulfur': ('PH', 'CA', 'RU', 'UA', 'IL'),
    'latex': ('BR', 'NG', 'PH'),
    'bauxite': ('BR', 'IN', 'VE', 'GN', 'AU'),
    'rare_earths': ('CN', 'IN', 'US', 'RU', 'AU'),
    'tantalum': ('NG', 'VE', 'CD', 'EG'),
    'beryllium': ('US', 'BR'),
    'uranium_ore': ('CA', 'DE', 'RU', 'UA', 'NE', 'KZ', 'AU'),
}
URANIUM_PATCHES = {'CA': 2, 'DE': 1, 'RU': 1, 'UA': 1, 'NE': 1, 'KZ': 1, 'AU': 1}
# Sulfur is intentionally absent: refineries can supply it without a local deposit.
NUCLEAR_RESOURCE_REQUIREMENTS = (
    'uranium_ore',
    'beryllium',
    'saltpeter',
    'tantalum',
    'copper',
    'bauxite',
    'latex',
    'rare_earths',
)
DEFENSE_CATEGORIES = {
    'stake_fence': ['ground'],
    'spike_pit': ['ground'],
    'barricade': ['ground'],
    'palisade': ['ground'],
    'brick_wall': ['ground'],
    'stone_wall': ['ground'],
    'fortress': ['ground', 'artillery'],
    'coastal_tower': ['sea'],
    'star_fort': ['ground', 'artillery'],
    'coastal_fort': ['sea'],
    'trench_and_barbed_wire': ['ground'],
    'concrete_bunker': ['ground', 'artillery'],
    'sea_mines': ['sea'],
    'coastal_battery': ['sea'],
    'anti_aircraft_gun': ['air'],
    'tank_traps': ['ground'],
    'minefield': ['ground'],
    'hardened_bunker': ['ground', 'artillery'],
    'anti_ship_missile_battery': ['sea'],
    'sam_site': ['air'],
    'missile_defense': ['missile'],
    'missile_shield': ['missile'],
    'fallout_shelter': [],
}
BURNS = frozenset(('stake_fence', 'barricade', 'palisade'))
FALLOUT_SHELTERS = frozenset(('fallout_shelter',))

# item, research level, facility, one prototype's ingredients. Existing recipes
# are updated with their research tier only; their costs and work times stay intact.
GOODS = [
    ('rope', 0, None, {'animal_hide': 2}),
    ('pitch', 0, 'furnace', {'timber': 3}),
    ('clay_pot', 0, 'furnace', {'clay': 2}),
    ('bronze', 1, 'furnace', {'copper': 3, 'tin': 1}),
    ('brick', 1, 'furnace', {'clay': 2, 'coal': 1}),
    ('wheel', 1, 'workshop', {'lumber': 4, 'iron_ingot': 1}),
    ('charcoal', 3, 'furnace', {'timber': 2}),
    ('gunpowder', 3, 'powder_mill', {'saltpeter': 3, 'sulfur': 1, 'charcoal': 1}),
    ('iron_shot', 3, 'furnace', {'iron_ingot': 2}),
    ('cannon_barrel', 3, 'furnace', {'bronze': 4}),
    ('steel', 4, 'smelter', {'iron_ingot': 2, 'coal': 1}),
    ('aluminum', 4, 'smelter', {'bauxite': 4, 'coal': 2}),
    ('cement', 4, 'furnace', {'stone': 2, 'clay': 1, 'coal': 1}),
    ('concrete', 4, None, {'cement': 1, 'stone': 2}),
    ('fuel', 4, 'refinery', {'oil': 2}),
    ('rubber', 4, 'factory', {'latex': 2, 'sulfur': 1}),
    ('copper_wire', 4, 'workshop', {'copper': 2}),
    ('explosive', 4, 'chemical_plant', {'fuel': 1, 'saltpeter': 2, 'sulfur': 1}),
    ('shell', 4, 'factory', {'steel': 1, 'explosive': 1}),
    ('bomb', 4, 'factory', {'steel': 2, 'explosive': 3}),
    ('barbed_wire', 4, 'factory', {'steel': 1}),
    ('engine', 4, 'factory', {'steel': 4, 'copper_wire': 2, 'rubber': 1}),
    ('plastic', 5, 'refinery', {'oil': 2}),
    ('electronics', 5, 'electronics_plant', {'copper_wire': 2, 'plastic': 1, 'tantalum': 1}),
    ('guidance_system', 5, 'electronics_plant', {'electronics': 2, 'rare_earths': 1, 'aluminum': 1}),
    ('jet_engine', 5, 'factory', {'aluminum': 6, 'steel': 4, 'electronics': 1, 'rare_earths': 1}),
    ('rocket_fuel', 5, 'chemical_plant', {'aluminum': 2, 'saltpeter': 2, 'rubber': 1}),
    ('rocket', 5, 'factory', {'rocket_fuel': 1, 'explosive': 1, 'aluminum': 1}),
    ('torpedo', 5, 'factory', {'steel': 2, 'explosive': 2, 'electronics': 1}),
    ('airframe', 5, 'factory', {'aluminum': 8, 'steel': 2}),
    ('rocket_body', 5, 'missile_works', {'aluminum': 10, 'steel': 4, 'electronics': 1}),
    ('yellowcake', 6, 'uranium_mill', {'uranium_ore': 2}),
    ('enriched_uranium', 6, 'enrichment_plant', {'yellowcake': 2}),
    ('neutron_reflector', 6, 'factory', {'beryllium': 2, 'steel': 1}),
    (
        'nuclear_warhead',
        6,
        'missile_works',
        {'enriched_uranium': 2, 'neutron_reflector': 1, 'explosive': 4, 'electronics': 2},
    ),
]
# item, tier, category, damage, range, ingredients, facility
WEAPONS = [
    ('log_ram', 0, 'ground', 3, 1, {'timber': 6}, None),
    ('stone_thrower', 0, 'artillery', 4, 1, {'timber': 4, 'rope': 2}, None),
    ('fire_pot_sling', 0, 'artillery', 6, 1, {'timber': 4, 'rope': 2, 'clay_pot': 2, 'pitch': 1}, None),
    ('war_canoe', 0, 'sea', 5, 1, {'timber': 8, 'flint': 2}, None),
    ('battering_ram', 1, 'ground', 8, 1, None, None),
    ('scorpion', 1, 'artillery', 12, 2, None, None),
    ('catapult', 1, 'artillery', 80, 2, None, None),
    ('war_galley', 1, 'sea', 60, 2, None, None),
    ('fire_thrower', 2, 'ground', 120, 1, None, None),
    ('siege_tower', 2, 'ground', 150, 1, {'lumber': 30, 'leather': 10, 'wheel': 4}, 'workshop'),
    ('trebuchet', 2, 'artillery', 200, 3, None, None),
    ('fire_ship', 2, 'sea', 100, 1, {'lumber': 20, 'pitch': 10, 'oil': 5}, 'workshop'),
    ('powder_keg_wagon', 3, 'ground', 250, 1, {'gunpowder': 10, 'lumber': 6, 'wheel': 2}, 'workshop'),
    ('rocket_cart', 3, 'artillery', 250, 2, {'lumber': 10, 'gunpowder': 8, 'wheel': 2}, 'workshop'),
    ('cannon', 3, 'artillery', 300, 2, {'cannon_barrel': 2, 'gunpowder': 6, 'iron_shot': 6, 'wheel': 2}, 'workshop'),
    ('mortar', 3, 'artillery', 350, 3, {'cannon_barrel': 3, 'gunpowder': 8, 'iron_shot': 6}, 'workshop'),
    ('bombard', 3, 'artillery', 400, 3, None, None),
    ('galleon', 3, 'sea', 350, 2, {'lumber': 60, 'cannon_barrel': 4, 'gunpowder': 10, 'rope': 10}, 'shipyard'),
    ('armored_car', 4, 'ground', 500, 1, {'steel': 8, 'engine': 1, 'rubber': 4, 'fuel': 4}, 'factory'),
    ('tank', 4, 'ground', 1000, 1, {'steel': 20, 'engine': 2, 'fuel': 6, 'shell': 6}, 'factory'),
    ('howitzer', 4, 'artillery', 700, 3, {'steel': 10, 'shell': 8, 'rubber': 2}, 'factory'),
    ('railway_gun', 4, 'artillery', 1200, 4, {'steel': 40, 'engine': 2, 'shell': 12}, 'factory'),
    ('ironclad', 4, 'sea', 600, 2, {'steel': 30, 'engine': 1, 'coal': 20, 'shell': 6}, 'shipyard'),
    ('battleship', 4, 'sea', 1200, 3, {'steel': 60, 'engine': 4, 'fuel': 20, 'shell': 12}, 'shipyard'),
    ('biplane_bomber', 4, 'air', 600, 4, {'lumber': 10, 'leather': 6, 'engine': 1, 'fuel': 4, 'bomb': 4}, 'airfield'),
    (
        'main_battle_tank',
        5,
        'ground',
        1800,
        1,
        {'steel': 30, 'engine': 2, 'electronics': 2, 'fuel': 10, 'shell': 8},
        'factory',
    ),
    ('rocket_artillery', 5, 'artillery', 1500, 5, {'steel': 10, 'engine': 1, 'electronics': 2, 'rocket': 8}, 'factory'),
    ('drone', 5, 'air', 800, 5, {'aluminum': 4, 'engine': 1, 'electronics': 2, 'explosive': 2}, 'airfield'),
    (
        'attack_helicopter',
        5,
        'air',
        1400,
        4,
        {'aluminum': 10, 'jet_engine': 1, 'electronics': 2, 'fuel': 8, 'rocket': 6},
        'airfield',
    ),
    (
        'jet_bomber',
        5,
        'air',
        2000,
        6,
        {'airframe': 1, 'jet_engine': 2, 'electronics': 3, 'fuel': 12, 'bomb': 8},
        'airfield',
    ),
    (
        'destroyer',
        5,
        'sea',
        1800,
        4,
        {'steel': 60, 'jet_engine': 2, 'electronics': 4, 'fuel': 20, 'shell': 10},
        'shipyard',
    ),
    ('submarine', 5, 'sea', 2200, 4, {'steel': 60, 'engine': 2, 'electronics': 6, 'torpedo': 6}, 'shipyard'),
    (
        'cruise_missile',
        5,
        'missile',
        2500,
        6,
        {'airframe': 1, 'jet_engine': 1, 'guidance_system': 1, 'explosive': 4, 'fuel': 4},
        'missile_works',
    ),
    (
        'ballistic_missile',
        5,
        'missile',
        3000,
        10,
        {'rocket_body': 1, 'rocket_fuel': 8, 'guidance_system': 1, 'explosive': 6},
        'missile_works',
    ),
    (
        'atomic_bomber',
        6,
        'air',
        5000,
        8,
        {'airframe': 1, 'jet_engine': 4, 'electronics': 4, 'fuel': 20, 'nuclear_warhead': 1},
        'airfield',
    ),
    (
        'nuclear_missile',
        6,
        'missile',
        10000,
        72,
        {'rocket_body': 1, 'rocket_fuel': 20, 'guidance_system': 2, 'nuclear_warhead': 1},
        'missile_works',
    ),
]
# item, tier, health, size, ingredients
DEFENSE_ROWS = [
    ('stake_fence', 0, 10, 1, {'timber': 4}),
    ('spike_pit', 0, 15, 1, {'timber': 2, 'flint': 2}),
    ('barricade', 1, 30, 1, None),
    ('palisade', 1, 60, 1, {'lumber': 12, 'rope': 2}),
    ('brick_wall', 2, 80, 1, {'brick': 12}),
    ('stone_wall', 2, 100, 1, None),
    ('fortress', 2, 400, 2, None),
    ('coastal_tower', 2, 150, 2, {'stone_block': 20, 'iron_ingot': 4}),
    ('star_fort', 3, 700, 2, {'brick': 60, 'stone_block': 20, 'cannon_barrel': 2}),
    ('coastal_fort', 3, 500, 2, {'stone_block': 30, 'cannon_barrel': 4, 'gunpowder': 8}),
    ('trench_and_barbed_wire', 4, 500, 1, {'barbed_wire': 10, 'lumber': 10}),
    ('concrete_bunker', 4, 1200, 2, {'concrete': 20, 'steel': 6}),
    ('sea_mines', 4, 600, 1, {'steel': 6, 'explosive': 6}),
    ('coastal_battery', 4, 1000, 2, {'concrete': 10, 'steel': 10, 'shell': 8}),
    ('anti_aircraft_gun', 4, 800, 2, {'steel': 8, 'shell': 8}),
    ('tank_traps', 5, 900, 1, {'concrete': 20, 'steel': 10}),
    ('minefield', 5, 1200, 2, {'explosive': 12, 'steel': 4, 'electronics': 1}),
    ('hardened_bunker', 5, 2000, 2, {'concrete': 40, 'steel': 20, 'electronics': 2}),
    ('anti_ship_missile_battery', 5, 1800, 2, {'steel': 10, 'electronics': 4, 'rocket': 6}),
    ('sam_site', 5, 2000, 2, {'steel': 10, 'electronics': 6, 'rocket': 6, 'guidance_system': 1}),
    ('missile_defense', 5, 2500, 2, {'steel': 10, 'electronics': 6, 'guidance_system': 2, 'rocket_fuel': 8}),
    (
        'missile_shield',
        6,
        6000,
        3,
        {'steel': 20, 'aluminum': 10, 'electronics': 10, 'guidance_system': 4, 'rocket_fuel': 20},
    ),
    ('fallout_shelter', 6, 3000, 3, {'concrete': 60, 'steel': 20}),
]
PRODUCTION_BUILDINGS = {
    'flint_quarry': 'flint',
    'clay_pit': 'clay',
    'copper_mine': 'copper',
    'tin_mine': 'tin',
    'saltpeter_mine': 'saltpeter',
    'sulfur_mine': 'sulfur',
    'latex_plantation': 'latex',
    'bauxite_mine': 'bauxite',
    'rare_earth_mine': 'rare_earths',
    'tantalum_mine': 'tantalum',
    'beryllium_mine': 'beryllium',
    'uranium_mine': 'uranium_ore',
}
INDUSTRIAL_BUILDINGS = {
    'powder_mill': 3,
    'shipyard': 3,
    'smelter': 4,
    'refinery': 4,
    'chemical_plant': 4,
    'factory': 4,
    'airfield': 4,
    'electronics_plant': 5,
    'missile_works': 5,
    'uranium_mill': 6,
    'enrichment_plant': 6,
}


def extend_catalog(buildings, recipes, units, defenses, defense_sizes):
    """Extend the established catalog while preserving every existing recipe and statistic."""
    for recipe in recipes.values():
        recipe['research_level'] = 0
    for item, level, facility, inputs in GOODS:
        recipes[item] = {
            'inputs': inputs,
            'seconds': max(120, level * 300),
            'facility': facility,
            'research_level': level,
        }
    recipes['enriched_uranium']['seconds'] = 7200
    recipes['fuel']['byproduct'] = {'item': 'sulfur', 'per': 5, 'amount': 1}
    fire = {'fire_pot_sling', 'fire_thrower', 'fire_ship', 'rocket_cart'}
    for item, level, category, damage, reach, inputs, facility in WEAPONS:
        units.setdefault(
            item, {'damage': damage, 'range': reach, 'size': 2 if level < 3 else 3, 'sea': category == 'sea'}
        )
        units[item].update(
            category=category, fire=item in fire, nuclear=level == 6, unlimited_range=item == 'nuclear_missile'
        )
        if inputs is not None:
            recipes[item] = {'inputs': inputs, 'seconds': max(300, level * 7200), 'facility': facility}
        recipes[item]['research_level'] = level
    for item, level, health, size, inputs in DEFENSE_ROWS:
        defenses[item] = health
        defense_sizes[item] = size
        if inputs is not None:
            recipes[item] = {'inputs': inputs, 'seconds': max(1200, level * 7200), 'facility': None}
        recipes[item]['research_level'] = level
    for item, resource in PRODUCTION_BUILDINGS.items():
        buildings[item] = {'resource': resource, 'size': 2}
    for item in (*INDUSTRIAL_BUILDINGS, 'school'):
        buildings[item] = {'resource': None, 'size': 3}
    buildings['school']['max_level'] = 6
    buildings['factory']['upgrades_from'] = 'workshop'
    buildings['shipyard']['coast_only'] = True
    for item in (*PRODUCTION_BUILDINGS, *INDUSTRIAL_BUILDINGS, 'school'):
        level = (
            RESOURCE_RESEARCH_LEVELS[PRODUCTION_BUILDINGS[item]]
            if item in PRODUCTION_BUILDINGS
            else INDUSTRIAL_BUILDINGS.get(item, 0)
        )
        recipes[item] = {
            'inputs': {'timber': 20, 'stone': 20},
            'seconds': 3600,
            'facility': None,
            'research_level': level,
        }
