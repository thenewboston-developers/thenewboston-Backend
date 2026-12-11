"""Reusable coarse geographic templates, expressed as longitude/latitude polygons.

The 5-degree world is deliberately a game map, not a map of political boundaries.
Adding a country only requires a template here. Tile generation uses its resource
weights and richness; all tournaments reuse the same world footprint.
"""

COUNTRIES = {
    'US': {
        'name': 'United States',
        'polygon': [(-125, 49), (-67, 49), (-80, 25), (-99, 26), (-117, 32)],
        'rich': ['wheat', 'oil'],
        'poor': [],
        'food': 'wheat',
    },
    'IN': {
        'name': 'India',
        'polygon': [(68, 24), (77, 35), (90, 27), (80, 7), (73, 15)],
        'rich': ['wheat', 'coal', 'iron_ore', 'animal_hide'],
        'poor': ['oil', 'timber'],
        'food': 'wheat',
    },
    'PH': {
        'name': 'Philippines',
        'polygon': [(118, 20), (126, 20), (128, 6), (118, 6)],
        'rich': ['fish', 'timber'],
        'poor': ['iron_ore', 'coal', 'oil'],
        'food': 'fish',
        'island': True,
    },
    'DE': {
        'name': 'Germany',
        'polygon': [(5, 55), (15, 55), (15, 47), (5, 47)],
        'rich': ['coal', 'timber', 'stone'],
        'poor': ['oil', 'fish'],
        'food': 'wheat',
    },
    'NG': {
        'name': 'Nigeria',
        'polygon': [(2, 14), (15, 14), (14, 4), (3, 4)],
        'rich': ['oil', 'animal_hide', 'fish'],
        'poor': ['iron_ore', 'wheat'],
        'food': 'fish',
    },
    'CN': {
        'name': 'China',
        'polygon': [(74, 40), (88, 49), (120, 54), (135, 48), (125, 24), (108, 18), (97, 28)],
        'rich': ['coal', 'iron_ore', 'stone', 'wheat'],
        'poor': ['oil', 'timber'],
        'food': 'wheat',
    },
    'GB': {
        'name': 'United Kingdom',
        'polygon': [(-8, 60), (2, 59), (3, 50), (-7, 50)],
        'rich': ['fish', 'coal', 'stone'],
        'poor': ['timber', 'wheat'],
        'food': 'fish',
        'island': True,
    },
    'BR': {
        'name': 'Brazil',
        'polygon': [(-74, 5), (-51, 5), (-34, -7), (-49, -34), (-58, -26), (-70, -10)],
        'rich': ['timber', 'iron_ore', 'animal_hide'],
        'poor': ['coal'],
        'food': 'wheat',
    },
    'CA': {
        'name': 'Canada',
        'polygon': [(-140, 69), (-110, 80), (-60, 75), (-52, 50), (-125, 49)],
        'rich': ['timber', 'oil', 'fish', 'animal_hide'],
        'poor': ['wheat'],
        'food': 'fish',
        'frozen': True,
    },
    'VE': {
        'name': 'Venezuela',
        'polygon': [(-73, 12), (-60, 10), (-60, 1), (-70, 1)],
        'rich': ['oil', 'iron_ore'],
        'poor': ['wheat', 'coal'],
        'food': 'fish',
    },
    'RU': {
        'name': 'Russia',
        'polygon': [
            (28, 60),
            (40, 70),
            (90, 77),
            (180, 67),
            (180, 55),
            (150, 50),
            (135, 50),
            (120, 55),
            (60, 55),
            (50, 50),
            (40, 50),
            (28, 55),
        ],
        'rich': ['timber', 'oil', 'iron_ore', 'coal'],
        'poor': ['wheat'],
        'food': 'wheat',
        'frozen': True,
    },
    'UA': {
        'name': 'Ukraine',
        'polygon': [(22, 52), (34, 52), (40, 49), (38, 45), (30, 45), (22, 48)],
        'rich': ['wheat', 'iron_ore', 'coal'],
        'poor': ['oil'],
        'food': 'wheat',
    },
    # Each small country gets a distinct, enlarged plot on the five-degree game map.
    'IL': {
        'name': 'Israel',
        'polygon': [(30, 35), (35, 35), (35, 30), (30, 30)],
        'rich': ['stone', 'wheat'],
        'poor': ['timber', 'coal', 'oil'],
        'food': 'wheat',
    },
    'PS': {
        'name': 'Palestine',
        'polygon': [(35, 35), (40, 35), (40, 30), (35, 30)],
        'rich': ['stone', 'wheat'],
        'poor': ['timber', 'coal', 'oil'],
        'food': 'wheat',
    },
    'EG': {
        'name': 'Egypt',
        'polygon': [(25, 30), (35, 30), (35, 22), (25, 22)],
        'rich': ['wheat', 'stone', 'oil'],
        'poor': ['timber', 'coal'],
        'food': 'wheat',
    },
    'CL': {
        'name': 'Chile',
        # Widen the narrow coast to keep a continuous footprint on the five-degree game map.
        'polygon': [(-76, -17), (-70, -17), (-69, -40), (-70, -55), (-76, -55)],
        'rich': ['stone', 'iron_ore', 'fish'],
        'poor': ['coal', 'oil', 'wheat'],
        'food': 'fish',
    },
    'CD': {
        'name': 'Democratic Republic of the Congo',
        'polygon': [(12, 5), (30, 5), (31, -10), (24, -14), (12, -6)],
        'rich': ['timber', 'iron_ore', 'animal_hide'],
        'poor': ['coal', 'oil'],
        'food': 'wheat',
    },
    'GN': {
        'name': 'Guinea',
        'polygon': [(-15, 13), (-8, 13), (-8, 7), (-12, 7), (-15, 10)],
        'rich': ['timber', 'stone', 'iron_ore'],
        'poor': ['coal', 'oil'],
        'food': 'wheat',
    },
    'NE': {
        'name': 'Niger',
        'polygon': [(0, 24), (16, 24), (16, 14), (2, 14)],
        'rich': ['stone', 'animal_hide'],
        'poor': ['timber', 'fish'],
        'food': 'wheat',
    },
    'KZ': {
        'name': 'Kazakhstan',
        'polygon': [(47, 50), (60, 54), (85, 54), (88, 49), (74, 40), (55, 41), (47, 45)],
        'rich': ['wheat', 'iron_ore', 'coal', 'oil'],
        'poor': ['timber', 'fish'],
        'food': 'wheat',
    },
    'AU': {
        'name': 'Australia',
        'polygon': [
            (113, -22),
            (122, -14),
            (132, -12),
            (137, -17),
            (143, -11),
            (153, -25),
            (151, -38),
            (133, -35),
            (115, -35),
        ],
        'rich': ['wheat', 'iron_ore', 'coal', 'animal_hide'],
        'poor': ['timber'],
        'food': 'wheat',
    },
}
CONTINENTS = [
    [(-168, 72), (-130, 72), (-110, 82), (-52, 75), (-55, 45), (-80, 10), (-100, 18), (-125, 48), (-168, 55)],
    [(-82, 12), (-50, 10), (-34, -8), (-55, -56), (-75, -50)],
    [(-12, 36), (-10, 72), (40, 75), (80, 78), (180, 65), (180, 50), (130, 20), (105, -8), (95, 5), (75, 8), (55, 25)],
    [
        (-17, 15),
        (-17, 21),
        (-6, 36),
        (10, 37),
        (32, 32),
        (43, 12),
        (51, 12),
        (49, 2),
        (40, -12),
        (33, -26),
        (18, -35),
        (12, -17),
        (9, 4),
        (-3, 5),
        (-16, 12),
    ],
    [(112, -10), (155, -10), (153, -39), (115, -35)],
    [(43, -12), (51, -12), (50, -26), (44, -25)],
    [(166, -34), (178, -35), (175, -47), (166, -47)],
]
WIDTH, HEIGHT = 72, 36


# These are the reusable economic part of each country's template. Geography is
# deliberately coarse at five degrees per plot; starting_size counts its shape,
# including the sea between islands, rather than granting identical rectangles.
RESOURCE_NAMES = ('timber', 'stone', 'iron_ore', 'coal', 'wheat', 'animal_hide', 'fish', 'oil')
for _code, _template in COUNTRIES.items():
    _weights = {
        resource: (1 if resource in _template['poor'] else 14 if resource in _template['rich'] else 4)
        for resource in RESOURCE_NAMES
        if resource != 'fish'
    }
    _total = sum(_weights.values())
    _template['terrain_shares'] = {resource: weight / _total for resource, weight in _weights.items()}
    _template['richness'] = {
        resource: ([2.0, 5.0] if resource in _template['rich'] else [0.2, 1.2]) for resource in RESOURCE_NAMES
    }
    _template['deposit_capacity'] = {
        resource: (50000 if resource in _template['rich'] else 3000) for resource in RESOURCE_NAMES
    }
    if _code == 'US':
        # A broad resource mix, with restrained yields despite its large area.
        _template['richness'] = {resource: [0.3, 1.0] for resource in RESOURCE_NAMES}
    if _code == 'VE':
        _template['richness']['oil'] = [8.0, 20.0]


def inside(lon, lat, points):
    hit = False
    previous = points[-1]
    for current in points:
        x1, y1 = previous
        x2, y2 = current
        if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
            hit = not hit
        previous = current
    return hit


for _template in COUNTRIES.values():
    _template['starting_size'] = sum(
        inside(-177.5 + 5 * x, 87.5 - 5 * y, _template['polygon']) for y in range(HEIGHT) for x in range(WIDTH)
    )


def world_plots(tribes):
    owners = {t['country_code']: t['id'] for t in tribes}
    plots = []
    for y in range(HEIGHT):
        for x in range(WIDTH):
            lon, lat = -177.5 + 5 * x, 87.5 - 5 * y
            code = next((c for c, t in COUNTRIES.items() if inside(lon, lat, t['polygon'])), None)
            land = any(inside(lon, lat, p) for p in CONTINENTS)
            if code:
                land = not COUNTRIES[code].get('island') or (x + y) % 3 != 0
            plots.append(
                {
                    'id': y * WIDTH + x + 1,
                    'x': x,
                    'y': y,
                    'terrain': 'land' if land else 'sea',
                    'country_code': code,
                    'tribe_id': owners.get(code),
                    'price': 100,
                }
            )
    # Fish-fed countries own coastal fishing grounds at kickoff, and island
    # countries include intervening sea. Nearby unclaimed islands allow expansion.
    for code, template in COUNTRIES.items():
        homes = [p for p in plots if p['country_code'] == code]
        if template['food'] == 'fish' and homes and code in owners:
            coastal = next(
                (
                    p
                    for p in plots
                    if p['tribe_id'] is None
                    and p['terrain'] == 'sea'
                    and any(max(abs(p['x'] - h['x']), abs(p['y'] - h['y'])) == 1 for h in homes)
                ),
                None,
            )
            if coastal:
                coastal.update(tribe_id=owners[code], country_code=code)
        if template.get('island') and homes:
            edge = homes[-1]
            candidate = next(
                (
                    p
                    for p in plots
                    if p['tribe_id'] is None
                    and p['terrain'] == 'sea'
                    and p['x'] == edge['x'] + 1
                    and p['y'] == edge['y']
                ),
                None,
            )
            if candidate:
                candidate['terrain'] = 'land'
    return plots
