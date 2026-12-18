"""Deterministic health, category counters and nuclear area combat, independent of HTTP and persistence.

All damage passes through one resolver, so a public forecast is the same calculation as a landing.
"""

from collections import Counter

from .rules import (
    BUILDINGS,
    BURNS,
    CAPITAL,
    CAPITAL_HEALTH,
    CATEGORIES,
    DEFENSE_CATEGORIES,
    DEFENSES,
    FALLOUT_SHELTERS,
    RECIPES,
    UNITS,
    work_seconds,
)

TRAVEL_SECONDS_PER_PLOT = 7200


def maximum_health(entity):
    item = entity['item']
    if entity['status'] == 'constructing':
        return None
    if item in UNITS:
        return UNITS[item]['damage']
    if item in DEFENSES:
        return DEFENSES[item]
    if item == CAPITAL:
        return CAPITAL_HEALTH
    if BUILDINGS.get(item, {}).get('resource'):
        return 50 * entity['level']
    return None


def health(entity):
    maximum = maximum_health(entity)
    return None if maximum is None else max(0, min(maximum, entity.get('health', maximum)))


def normalize(entity):
    """Give live legacy placements full health once, without ever healing recorded damage."""
    maximum = maximum_health(entity)
    entity.pop('target_id', None)
    if maximum is not None:
        entity.setdefault('health', maximum)
    if entity['item'] in UNITS:
        entity.setdefault('armed', True)


def targetable(entity):
    """Whether an attack can be aimed at this: a weapon, a production building or a capital, with health left."""
    item = entity['item']
    return bool(health(entity) and (item in UNITS or item == CAPITAL or BUILDINGS.get(item, {}).get('resource')))


def pinned(state, entity_id):
    return any(a['target_id'] == entity_id and a['status'] == 'in_flight' for a in state.get('attacks', []))


def recovery(entity, kind, facility_level=1):
    """The prepaid amount of work. Repair restores this missing health even if another attack lands during work."""
    maximum = maximum_health(entity)
    if maximum is None or entity.get('recovery_job_id') or entity['status'] != 'ready' or entity.get('listing_id'):
        return None
    item = entity['item']
    if item == CAPITAL:
        # What a capital loses stays lost. Repairing it would only put those points back within a rival's reach.
        return None
    if kind == 'rearm':
        if item not in UNITS or entity.get('armed', True):
            return None
        numerator, denominator = 1, 2
    else:
        if health(entity) == maximum:
            return None
        numerator, denominator = maximum - health(entity), maximum * 2
    multiplier = max(1, entity['level'] - 1) if item in BUILDINGS else 1
    seconds = 3600 * multiplier if item in BUILDINGS else work_seconds(item, facility_level)
    return {
        'inputs': {
            key: (amount * multiplier * numerator + denominator - 1) // denominator
            for key, amount in RECIPES[item]['inputs'].items()
        },
        'seconds': max(1, (seconds * numerator + denominator - 1) // denominator),
    }


def public_health(tournament, entity, *, facility_level=1):
    maximum = maximum_health(entity)
    return {
        'health': health(entity),
        'max_health': maximum,
        'armed': entity.get('armed', True) if entity['item'] in UNITS else None,
        'targetable': bool(targetable(entity)),
        'targeted': pinned(tournament.state, entity['id']),
        'repair': recovery(entity, 'repair', facility_level),
        'rearm': recovery(entity, 'rearm', facility_level),
    }


def forecast(sent, target, defenses, *, weapons=None):
    """Resolve each weapon against its counters, sharing defense health across the entire volley.

    Fire bypasses wooden defenses. A nuclear payload meets category defenses, then fallout shelters, before its
    remaining damage is applied independently to every weapon, production building and capital on the plot. Stable weapon
    IDs break ties within the counter-table category order, independent of request ordering. This calculation never
    mutates persisted entities.
    """
    remaining = {e['id']: health(e) or 0 for e in defenses}
    remaining.setdefault(target['id'], health(target) or 0)
    initial = dict(remaining)
    defense_hits, target_hits = {}, {}
    stopped = wasted = 0
    nuclear = False
    # The scalar interface remains useful for old stored forecasts and generic Ground calculations.
    volley = weapons if weapons is not None else [{'id': 0, 'damage': sent, 'category': 'ground'}]
    for weapon in sorted(
        volley, key=lambda w: (CATEGORIES.index(UNITS.get(w.get('item'), w).get('category', 'ground')), w['id'])
    ):
        spec = UNITS.get(weapon.get('item'), weapon)
        category = spec.get('category', 'ground')
        is_nuclear = bool(spec.get('nuclear'))
        nuclear |= is_nuclear
        left = weapon['damage']
        counters = [
            e
            for e in defenses
            if e['item'] in DEFENSES
            and remaining[e['id']]
            and category in DEFENSE_CATEGORIES.get(e['item'], [])
            and not (spec.get('fire') and e['item'] in BURNS)
        ]
        counters.sort(key=lambda e: (remaining[e['id']], e['id']))
        if is_nuclear:
            counters.extend(
                sorted(
                    (e for e in defenses if e['item'] in FALLOUT_SHELTERS and remaining[e['id']]),
                    key=lambda e: (remaining[e['id']], e['id']),
                )
            )
        for defense in counters:
            if not left:
                break
            damage = min(left, remaining[defense['id']])
            remaining[defense['id']] -= damage
            defense_hits[defense['id']] = defense
            stopped += damage
            left -= damage
        targets = sorted((e for e in defenses if targetable(e)), key=lambda e: e['id']) if is_nuclear else [target]
        if is_nuclear and targetable(target) and not any(e['id'] == target['id'] for e in targets):
            targets.append(target)
        if not targets:
            wasted += left
        for victim in targets:
            damage = min(left, remaining[victim['id']])
            remaining[victim['id']] -= damage
            target_hits[victim['id']] = victim
            wasted += left - damage

    def hits(entities):
        return [
            {
                'id': key,
                'item': entity['item'],
                'health': initial[key],
                'damage': initial[key] - remaining[key],
                'remaining': remaining[key],
            }
            for key, entity in entities.items()
        ]

    targets = hits(target_hits)
    landed = sum(hit['damage'] for hit in targets)
    return {
        'sent': sent,
        'stopped': stopped,
        'landed': landed,
        'wasted': wasted,
        'score': landed,
        'defenses': hits(defense_hits),
        'targets': targets,
        'nuclear': nuclear,
        'target_health': initial[target['id']],
        'target_remaining': remaining[target['id']],
    }


def _decider(row, rows):
    """What placed a country among the countries level with it on score: None when no other country has its score,
    `territory` or `production` for the first figure that told it apart from all of them, and `tied` when another
    country is level with it on all three, so that they share the place."""
    level = [other for other in rows if other is not row and other['score'] == row['score']]
    if not level:
        return None
    level = [other for other in level if other['territory'] == row['territory']]
    if not level:
        return 'territory'
    return 'tied' if any(other['production'] == row['production'] for other in level) else 'production'


def standings(state):
    """Every country in the order it stands, best first.

    Score decides: the health a country's attacks took from rival weapons, production buildings and capitals, less
    the health its own lost. Countries level on score are placed by the territory they control, and countries level
    on that too by the goods they have produced, so the standings are settled even when no attack has landed on
    anyone. Only countries level on all three share a place.

    A tournament that ended before territory and goods placed anyone keeps the order it ended with: its countries
    stand by score alone, and its rows carry neither figure. Goods are counted from the first time a tournament
    advances under these rules, which is what tells the two apart.
    """
    counted = all('produced' in t for t in state['tribes'])
    # A reader that leaves the world out, to stay light, goes by the count kept with each country
    held = Counter(plot['tribe_id'] for plot in state['plots']) if 'plots' in state else None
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
            # Plots of land and sea the country controls now: the land it began with and every plot it has claimed
            'territory': t.get('territory', 0) if held is None else held.get(t['id'], 0),
            # Units of goods gathered, made by production buildings and crafted since kickoff
            'production': t.get('produced', 0),
            'attacks': [],
        }
        for t in state['tribes']
    }
    for attack in state.get('attacks', []):
        if attack['status'] != 'landed':
            continue
        result = attack['result']
        rows[attack['attacker_id']]['outgoing'] += result['landed']
        target = rows[attack['target_tribe_id']]
        target['incoming'] += result['landed']
        target['raw_incoming'] += result['sent']
        target['blocked'] += result['stopped']
    for row in rows.values():
        row['score'] = row['outgoing'] - row['incoming']

    def figures(row):
        return (row['score'], row['territory'], row['production']) if counted else (row['score'],)

    ordered = sorted(rows.values(), key=lambda row: (*(-figure for figure in figures(row)), row['tribe_id']))
    previous, rank = None, 0
    for index, row in enumerate(ordered, 1):
        if figures(row) != previous:
            rank = index
        row['rank'], previous = rank, figures(row)
        if counted:
            row['decided_by'] = _decider(row, ordered)
        else:
            del row['territory'], row['production']
    return ordered
