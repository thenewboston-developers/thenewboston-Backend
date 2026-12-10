"""Deterministic health and single-target combat, independent of HTTP and persistence.

All damage passes through one resolver, so a public forecast is the same calculation as a landing. Future weapon
categories can filter this defense list without changing travel, health, or score accounting.
"""

from .rules import BUILDINGS, DEFENSES, RECIPES, UNITS, work_seconds

TRAVEL_SECONDS_PER_PLOT = 7200


def maximum_health(entity):
    item = entity['item']
    if entity['status'] == 'constructing':
        return None
    if item in UNITS:
        return UNITS[item]['damage']
    if item in DEFENSES:
        return DEFENSES[item]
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
    return bool(health(entity) and (entity['item'] in UNITS or BUILDINGS.get(entity['item'], {}).get('resource')))


def pinned(state, entity_id):
    return any(a['target_id'] == entity_id and a['status'] == 'in_flight' for a in state.get('attacks', []))


def recovery(entity, kind, facility_level=1):
    """The prepaid amount of work. Repair restores this missing health even if another attack lands during work."""
    maximum = maximum_health(entity)
    if maximum is None or entity.get('recovery_job_id') or entity['status'] != 'ready' or entity.get('listing_id'):
        return None
    item = entity['item']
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


def forecast(sent, target, defenses):
    """Wear down the weakest finished defenses first, then one target. Never spend more health than exists."""
    left = sent
    hits = []
    for defense in sorted(
        (e for e in defenses if e['item'] in DEFENSES and health(e)), key=lambda e: (health(e), e['id'])
    ):
        before = health(defense)
        damage = min(left, before)
        hits.append(
            {
                'id': defense['id'],
                'item': defense['item'],
                'health': before,
                'damage': damage,
                'remaining': before - damage,
            }
        )
        left -= damage
    target_health = health(target) or 0
    landed = min(left, target_health)
    return {
        'sent': sent,
        'stopped': sent - left,
        'landed': landed,
        'wasted': left - landed,
        'score': landed,
        'defenses': hits,
        'target_health': target_health,
        'target_remaining': target_health - landed,
    }


def standings(state):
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
    ordered = sorted(rows.values(), key=lambda row: (-row['score'], row['tribe_id']))
    previous, rank = None, 0
    for index, row in enumerate(ordered, 1):
        if row['score'] != previous:
            rank = index
        row['rank'], previous = rank, row['score']
    return ordered
