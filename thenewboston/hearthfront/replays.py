"""Public round snapshots and deterministic presentation time; no rule changes."""

from copy import deepcopy

from . import catalog, engine

# Eight lane attacks, four death lanes, abilities, and siege; a boss adds one
# strike (Neural Surge) or one Grand Finale frame, never both.
MAX_DURATION_MS = 21_300


def duration_ms(events):
    """Keep the next planning window clear of the bounded combat presentation."""
    kinds = {event['type'] for event in events}
    attacks = sum(event['type'] == 'attack' for event in events)
    death_lanes = {event['lane'] for event in events if event['type'] == 'death'}
    return min(
        MAX_DURATION_MS,
        1400  # Reveal both committed plans.
        + (1400 if kinds & {'place', 'retreat'} else 0)
        + (900 if kinds & {'item', 'rest', 'guard'} else 0)
        + attacks * 1100
        + len(death_lanes) * 1000
        + (900 if 'ability' in kinds else 0)
        + (1600 if 'fatigue' in kinds else 0)
        + (1400 if 'boss' in kinds else 0)
        + 900,  # Summary, including match completion.
    )


def build(previous, resolved):
    """Store only the latest replay, with no opponent hand or either deck order."""
    before = engine.public_state(previous)
    after = engine.public_state(resolved)
    events = [deepcopy(event) for event in after['log'][len(previous['log']) :] if event['round'] == previous['round']]
    cards = {}
    for board in before['sides'].values():
        for zone in ('hand', 'lanes', 'bench', 'fallen', 'spent'):
            for card in board.get(zone, []):
                if card is not None:
                    cards[card['id']] = deepcopy(card)
    # Reveal only played cards from the previously hidden enemy hand. Use the
    # original copies so deaths, healing and end-of-match levels do not appear
    # before their corresponding animation. Unplayed cards remain private.
    revealed_ids = {event['card_id'] for event in events if event['type'] in ('place', 'item')}
    for board in previous['sides'].values():
        for card in board['hand']:
            if card['id'] in revealed_ids:
                revealed = deepcopy(card)
                if revealed['type'] == 'character':
                    revealed['effective_attack'] = revealed['attack'] + revealed.get('match_attack_bonus', 0)
                cards[card['id']] = revealed
    return catalog.normalize_display_names(
        {
            'round': previous['round'],
            'before': before,
            'cards': cards,
            'events': events,
            'duration_ms': duration_ms(events),
        }
    )
