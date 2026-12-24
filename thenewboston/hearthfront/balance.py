"""Immutable combat snapshots and staff-only, bounded balance analysis.

These helpers never resolve a match, read a player's current deck, or alter cards.
Historical statistics describe the cards and rules used in that battle.
"""

import hashlib
import json
import os
from copy import deepcopy

from . import catalog

SCHEMA_VERSION = 1
ZONES = ('hand', 'deck', 'lanes', 'bench', 'fallen', 'spent')
CARD_FIELDS = frozenset(
    (
        'id',
        'definition_id',
        'name',
        'type',
        'edition_id',
        'element',
        'rarity',
        'starter',
        'level',
        'xp',
        'play_cost',
        'attack_cost',
        'base_attack',
        'base_health',
        'attack',
        'health',
        'max_health',
        'ability',
        'item_type',
        'amount',
        'last_order',
        'match_attack_bonus',
    )
)
EVENT_FIELDS = frozenset(
    (
        'round',
        'type',
        'message',
        'side',
        'target_side',
        'card_id',
        'target_id',
        'card_name',
        'target_name',
        'target_type',
        'lane',
        'amount',
        'health_before',
        'health_after',
        'health_lost',
        'raw_damage',
        'element_bonus',
        'card_element',
        'target_element',
        'guarded',
        'guard_prevented',
        'shield_absorbed',
        'starter',
        'item_type',
        'winner',
        'reason',
        'plans',
        'targets',
        'health_lost_by_side',
        'source_type',
        'barrier_prevented',
        'ability',
        'card_ids',
        'match_attack_bonus',
    )
)


def safe_card(card):
    return {key: deepcopy(value) for key, value in card.items() if key in CARD_FIELDS}


def side_cards(board):
    return [card for zone in ZONES for card in board.get(zone, []) if isinstance(card, dict)]


def snapshot_match(state):
    """Call exactly once after new_match; the private result must not reach live players."""
    rules = {
        name.lower(): deepcopy(getattr(catalog, name))
        for name in (
            'FORT_HEALTH',
            'LANE_COUNT',
            'DECK_SIZE',
            'MAX_COPIES',
            'OPENING_HAND',
            'MAX_ENERGY',
            'FATIGUE_ROUND',
            'XP_THRESHOLDS',
            'SURVIVAL_XP',
            'WIN_XP',
            'MAX_LEVEL',
            'LEVEL_BONUSES',
        )
    }
    rules.update(permanent_characters=True, full_health_at_battle_start=True)
    fingerprint = hashlib.sha256(
        json.dumps(
            {'rules': rules, 'catalog': catalog.CARD_DEFINITIONS},
            sort_keys=True,
            separators=(',', ':'),
        ).encode()
    ).hexdigest()
    return {
        'schema_version': SCHEMA_VERSION,
        'release': os.getenv('GIT_COMMIT', '') or os.getenv('SENTRY_RELEASE', ''),
        'rules_fingerprint': fingerprint,
        'rules': rules,
        # A chapter boss is part of that battle's rules, outside the shared fingerprint.
        'boss': deepcopy(state.get('boss')),
        'sides': {
            side: {
                'fort': board.get('fort'),
                'cards': [safe_card(card) for card in side_cards(board)],
                'opening_hand_ids': [card['id'] for card in board.get('hand', [])],
                'draw_order_ids': [card['id'] for card in board.get('deck', [])],
            }
            for side, board in state['sides'].items()
            if side in ('player', 'opponent')
        },
    }


def combat_events(state):
    return [
        {key: deepcopy(value) for key, value in event.items() if key in EVENT_FIELDS}
        for event in state.get('log', [])
        if isinstance(event, dict)
    ]


def battle_summary(match):
    state = match.state
    snapshot = state.get('_balance_snapshot') or {}
    events = combat_events(state)
    return {
        'id': str(match.id),
        'username': match.player.user.username,
        'created_at': match.created_at.isoformat(),
        'finished_at': match.finished_at.isoformat(),
        'winner': state.get('winner'),
        'round': state.get('round'),
        'resolved_rounds': sum(event.get('type') == 'reveal' for event in events),
        'finish_reason': next(
            (event.get('reason') for event in reversed(events) if event.get('type') == 'finish'), None
        ),
        'chapter_id': getattr(match, 'chapter_id', '') or None,
        'stage_number': getattr(match, 'stage_number', None),
        'fort_health': {side: state.get('sides', {}).get(side, {}).get('fort') for side in ('player', 'opponent')},
        'snapshot_available': bool(snapshot),
        'release': snapshot.get('release') or None,
        'rules_fingerprint': snapshot.get('rules_fingerprint'),
    }


def battle_detail(match):
    result = battle_summary(match)
    result.update(
        schema_version=SCHEMA_VERSION,
        initial_snapshot=deepcopy(match.state.get('_balance_snapshot')),
        events=combat_events(match.state),
        final_sides={
            side: {
                'fort': board.get('fort'),
                **{
                    zone: [safe_card(card) if isinstance(card, dict) else None for card in board.get(zone, [])]
                    for zone in ZONES
                },
            }
            for side, board in match.state.get('sides', {}).items()
            if side in ('player', 'opponent') and isinstance(board, dict)
        },
        history_quality='complete_start_snapshot' if result['snapshot_available'] else 'legacy_final_state_only',
    )
    return result


def card_metrics(matches):
    """Additive per-page metrics, separated by side and starting card level.

    A deck win is correlation, not proof that a card caused the win. Overkill does
    not count as damage. Legacy data never claims to know a starting card level.
    """
    rows = {}
    for match in matches:
        state, by_id = match.state, {}
        snapshot = state.get('_balance_snapshot') or {}
        for side in ('player', 'opponent'):
            cards = (
                (snapshot.get('sides', {}).get(side) or {}).get('cards')
                if snapshot
                else side_cards(state.get('sides', {}).get(side, {}))
            ) or []
            present = set()
            for card in cards:
                definition = card.get('definition_id')
                if not definition:
                    continue
                level = card.get('level') if snapshot else None
                key = (definition, side, level, snapshot.get('rules_fingerprint'), snapshot.get('release'))
                if key not in rows:
                    rows[key] = {
                        'definition_id': definition,
                        'name': card.get('name', definition),
                        'edition_id': card.get('edition_id', 'hearthlands'),
                        'side': side,
                        'starting_level': level,
                        'rules_fingerprint': snapshot.get('rules_fingerprint'),
                        'release': snapshot.get('release') or None,
                        **dict.fromkeys(
                            (
                                'deck_battles',
                                'deck_copies',
                                'wins',
                                'losses',
                                'draws',
                                'deployed_copies',
                                'attack_actions',
                                'character_damage',
                                'fort_damage',
                                'damage_taken',
                                'deaths',
                                'guard_actions',
                                'rest_actions',
                                'retreat_actions',
                                'healing',
                                'item_uses',
                                'guard_prevented',
                                'shield_absorbed',
                                'played_battles',
                                'played_wins',
                                'played_losses',
                                'played_draws',
                                'damage_events_without_hp_detail',
                            ),
                            0,
                        ),
                    }
                rows[key]['deck_copies'] += 1
                by_id[card.get('id')] = key
                present.add(key)
            for key in present:
                rows[key]['deck_battles'] += 1
                winner = state.get('winner')
                outcome = 'draws' if winner == 'draw' else 'wins' if winner == side else 'losses'
                rows[key][outcome] += 1
        deployed, played = set(), set()
        for event in combat_events(state):
            key = by_id.get(event.get('card_id'))
            target_key = by_id.get(event.get('target_id'))
            row = rows.get(key)
            kind = event.get('type')
            if kind == 'attack' and event.get('source_type') == 'fort' and target_key in rows:
                # A boss fort strike has no attacking card, but its target still takes damage.
                target = rows[target_key]
                target['damage_taken'] += max(0, event.get('health_lost', 0))
                target['guard_prevented'] += event.get('guard_prevented', 0)
                target['shield_absorbed'] += event.get('shield_absorbed', 0)
                continue
            if row is not None:
                if kind in ('place', 'item') and key not in played:
                    played.add(key)
                    row['played_battles'] += 1
                    winner = state.get('winner')
                    outcome = 'draws' if winner == 'draw' else 'wins' if winner == row['side'] else 'losses'
                    row[f'played_{outcome}'] += 1
                if kind == 'place' and event.get('card_id') not in deployed:
                    row['deployed_copies'] += 1
                    deployed.add(event['card_id'])
                if kind == 'attack':
                    row['attack_actions'] += 1
                    lost = event.get('health_lost')
                    if lost is None:
                        before, after = event.get('health_before'), event.get('health_after')
                        if isinstance(before, (int, float)) and isinstance(after, (int, float)):
                            lost = max(0, before - after)
                        else:
                            lost = 0
                            row['damage_events_without_hp_detail'] += 1
                    lost = max(0, lost)
                    destination = 'fort_damage' if event.get('target_type') == 'fort' else 'character_damage'
                    row[destination] += lost
                    if target_key in rows:
                        rows[target_key]['damage_taken'] += lost
                        rows[target_key]['guard_prevented'] += event.get('guard_prevented', 0)
                        rows[target_key]['shield_absorbed'] += event.get('shield_absorbed', 0)
                if kind in ('death', 'guard', 'rest', 'retreat', 'item'):
                    counter = {
                        'death': 'deaths',
                        'guard': 'guard_actions',
                        'rest': 'rest_actions',
                        'retreat': 'retreat_actions',
                        'item': 'item_uses',
                    }[kind]
                    row[counter] += 1
                if kind == 'rest' or (kind == 'item' and event.get('item_type') == 'heal'):
                    row['healing'] += max(0, event.get('amount', 0))
    for row in rows.values():
        decisive = row['wins'] + row['losses']
        row['decisive_win_rate'] = round(row['wins'] / decisive, 4) if decisive else None
        played_decisive = row['played_wins'] + row['played_losses']
        row['played_decisive_win_rate'] = round(row['played_wins'] / played_decisive, 4) if played_decisive else None
    return sorted(
        rows.values(),
        key=lambda row: (
            row['definition_id'],
            row['side'],
            row['starting_level'] or 0,
            row['rules_fingerprint'] or '',
            row['release'] or '',
        ),
    )
