"""Authoritative, controller-independent simultaneous battle rules.

All public operations are pure: input state and plans are never mutated. Plans
contain placements, item attachments, and orders; omitted orders mean Rest.
The opening hand is four cards, with a draw at the start of rounds 2 onward.
Rest heals before combat. Retreat happens before attacks choose their targets.
"""

import random
from collections import Counter
from copy import deepcopy

from . import catalog

SIDES = ('player', 'opponent')
ORDERS = frozenset(('attack', 'guard', 'rest', 'retreat'))
ELEMENT_BEATS = {'water': 'fire', 'fire': 'nature', 'nature': 'lightning', 'lightning': 'water'}
# Chapter bosses keep a normal 25-health fort and add one public, passive rule.
BOSS_ABILITIES = {
    # Once, when the boss fort ends a round at or below half health.
    'grand_finale': {'name': 'Grand Finale', 'amount': 1, 'threshold': catalog.FORT_HEALTH // 2},
    # One boss lane each round, from lane 1 moving right; weakens attacks into it.
    'orbital_barrier': {'name': 'Orbital Barrier', 'amount': 2},
    # On every second round, the fort strikes the highest-Attack enemy character.
    'neural_surge': {'name': 'Neural Surge', 'amount': 3, 'every': 2, 'element': 'lightning'},
}


class PlanError(ValueError):
    """An invalid deck, match state, or plan. Safe to expose to the player."""


def _other(side):
    if side not in SIDES:
        raise PlanError('Unknown side.')
    return 'opponent' if side == 'player' else 'player'


def _prepare_deck(cards):
    if not isinstance(cards, (list, tuple)) or len(cards) != catalog.DECK_SIZE:
        raise PlanError(f'A deck must contain {catalog.DECK_SIZE} cards.')
    prepared, ids, counts = [], set(), Counter()
    for value in cards:
        if not isinstance(value, dict):
            raise PlanError('Every card must be an owned card object.')
        definition_id = value.get('definition_id')
        if definition_id not in catalog.CARD_DEFINITIONS:
            raise PlanError('Unknown card definition.')
        card_id = str(value.get('id', ''))
        if not card_id or card_id in ids:
            raise PlanError('Each card copy must have a unique ID.')
        ids.add(card_id)
        counts[definition_id] += 1
        if counts[definition_id] > catalog.MAX_COPIES:
            raise PlanError(f'At most {catalog.MAX_COPIES} copies of each card are allowed.')
        card = catalog.make_card(
            definition_id,
            card_id=card_id,
            starter=value.get('starter', False),
            xp=value.get('xp', 0),
            level=value.get('level'),
        )
        card['battles'] = value.get('battles', value.get('matches', 0))
        card['wins'] = value.get('wins', 0)
        prepared.append(card)
    return prepared


def generate_opponent_cards(rng=None):
    rng = rng or random.Random()
    definitions = rng.sample(list(catalog.edition_character_ids('hearthlands')), 9)
    definitions = [definition_id for definition_id in definitions for _ in range(2)]
    definitions += [
        definition_id
        for definition_id in catalog.edition_item_ids('hearthlands', include_craft_only=False)
        for _ in range(2)
    ]
    return [catalog.make_card(definition_id, card_id=f'ai-{rng.getrandbits(96):024x}') for definition_id in definitions]


def _prepare_boss_round(state):
    """Publish this round's boss rule state so both planners see the same threat."""
    boss = state.get('boss')
    if not boss:
        return
    if boss['ability'] == 'orbital_barrier':
        boss['lane'] = (state['round'] - 1) % catalog.LANE_COUNT
    elif boss['ability'] == 'neural_surge':
        boss['surging'] = state['round'] % boss['every'] == 0


def _printed_attack(card):
    """Attack shown on the card: level and match bonuses, not this round's boost."""
    return card['attack'] + card.get('match_attack_bonus', 0)


def surge_target(board):
    """The lane and character a Neural Surge strikes: highest Attack, leftmost on ties."""
    occupied = [(lane, card) for lane, card in enumerate(board['lanes']) if card is not None]
    if not occupied:
        return None, None
    return max(occupied, key=lambda entry: (_printed_attack(entry[1]), -entry[0]))


def new_match(player_cards, opponent_cards=None, rng=None, boss=None):
    rng = rng or random.Random()
    if boss is not None and boss not in BOSS_ABILITIES:
        raise PlanError('Unknown boss ability.')
    decks = {
        'player': _prepare_deck(player_cards),
        'opponent': _prepare_deck(generate_opponent_cards(rng) if opponent_cards is None else opponent_cards),
    }
    if {card['id'] for card in decks['player']} & {card['id'] for card in decks['opponent']}:
        raise PlanError('The two sides must use distinct card copies.')
    state = {
        'id': f'match-{rng.getrandbits(96):024x}',
        'round': 1,
        'energy': 1,
        'status': 'active',
        'winner': None,
        'sides': {},
        'log': [],
        'destroyed_ids': [],
        'consumed_ids': [],
    }
    for side, deck in decks.items():
        rng.shuffle(deck)
        state['sides'][side] = {
            'fort': catalog.FORT_HEALTH,
            'hand': deck[: catalog.OPENING_HAND],
            'deck': deck[catalog.OPENING_HAND :],
            'lanes': [None] * catalog.LANE_COUNT,
            'bench': [],
            'fallen': [],
            'spent': [],
        }
    if boss is not None:
        state['boss'] = {'ability': boss, 'side': 'opponent', **deepcopy(BOSS_ABILITIES[boss])}
        if boss == 'grand_finale':
            state['boss']['active'] = False
        _prepare_boss_round(state)
    _log(state, 'start', 'The forts are ready. Plan your first round.')
    return state


def validate_plan(state, side, plan):
    """Return a canonical plan with energy_spent, or raise PlanError.

    Validation considers only the submitting side's cards and public rules.
    Opposing hidden plans are never consulted. The input remains untouched.
    """
    _other(side)
    if state.get('status') != 'active':
        raise PlanError('This match has already finished.')
    if not isinstance(plan, dict):
        raise PlanError('A plan must be an object.')
    if set(plan) - {'placements', 'items', 'orders', 'energy_spent'}:
        raise PlanError('Unknown plan field.')
    placements, items, orders = plan.get('placements', []), plan.get('items', []), plan.get('orders', {})
    if not isinstance(placements, list) or not isinstance(items, list) or not isinstance(orders, dict):
        raise PlanError('Use lists for placements and items, and an object for orders.')
    board = state['sides'][side]
    hand = {card['id']: card for card in board['hand']}
    characters = {card['id']: card for card in board['lanes'] if card is not None}
    occupied = {lane for lane, card in enumerate(board['lanes']) if card is not None}
    used, slots, normalized_placements, normalized_items = set(), set(), [], []
    energy = 0
    for placement in placements:
        if not isinstance(placement, dict) or set(placement) != {'card_id', 'lane'}:
            raise PlanError('A placement needs card_id and lane.')
        card_id, lane = placement['card_id'], placement['lane']
        if not isinstance(card_id, str) or card_id not in hand or hand[card_id]['type'] != 'character':
            raise PlanError('Place a character from your hand.')
        if card_id in used:
            raise PlanError('A card can only be played once.')
        if type(lane) is not int or not 0 <= lane < catalog.LANE_COUNT or lane in occupied:
            raise PlanError('Place characters in an empty lane between 0 and 3.')
        used.add(card_id)
        occupied.add(lane)
        characters[card_id] = hand[card_id]
        energy += hand[card_id]['play_cost']
        normalized_placements.append({'card_id': card_id, 'lane': lane})
    for attachment in items:
        if not isinstance(attachment, dict) or set(attachment) != {'card_id', 'target_id'}:
            raise PlanError('An item attachment needs card_id and target_id.')
        card_id, target_id = attachment['card_id'], attachment['target_id']
        if not isinstance(card_id, str) or card_id not in hand or hand[card_id]['type'] != 'item':
            raise PlanError('Use an item from your hand.')
        if card_id in used:
            raise PlanError('An item can only be used once.')
        if not isinstance(target_id, str) or target_id not in characters:
            raise PlanError('Attach items to one of your characters on the board.')
        slot = (target_id, hand[card_id]['item_type'])
        if slot in slots:
            raise PlanError('A character has only one heal, boost, and shield slot each round.')
        used.add(card_id)
        slots.add(slot)
        energy += hand[card_id]['play_cost']
        normalized_items.append({'card_id': card_id, 'target_id': target_id})
    normalized_orders = {}
    for card_id, order in orders.items():
        if not isinstance(card_id, str) or card_id not in characters:
            raise PlanError('Give orders only to your characters on the board.')
        if not isinstance(order, str) or order not in ORDERS:
            raise PlanError('An order must be attack, guard, rest, or retreat.')
        normalized_orders[card_id] = order
    for card_id, card in characters.items():
        order = normalized_orders.setdefault(card_id, 'rest')
        energy += card['attack_cost'] if order == 'attack' else int(order == 'guard')
    if energy > min(state['round'], catalog.MAX_ENERGY):
        raise PlanError('Your plan spends more energy than is available this round.')
    return {
        'placements': normalized_placements,
        'items': normalized_items,
        'orders': normalized_orders,
        'energy_spent': energy,
    }


def _log(state, kind, message, **details):
    state['log'].append({'round': state['round'], 'type': kind, 'message': message, **details})


def _all_cards(board):
    for zone in ('hand', 'deck', 'lanes', 'bench', 'fallen', 'spent'):
        yield from (card for card in board[zone] if card is not None)


def _damage(attacker, defender=None):
    damage = attacker['attack'] + attacker.get('match_attack_bonus', 0) + attacker.get('round_boost', 0)
    if defender is not None and ELEMENT_BEATS.get(attacker['element']) == defender['element']:
        damage += 1
    return damage


def _finish(state, winner, reason):
    state['status'], state['winner'], state['finish_reason'] = 'finished', winner, reason
    # Per-card results for the victory screen, deployed characters only.
    state['xp_awards'] = {}
    for side, board in state['sides'].items():
        fallen_ids = {card['id'] for card in board['fallen']}
        deployed_ids = {card['id'] for zone in ('lanes', 'bench', 'fallen') for card in board[zone] if card is not None}
        awards = state['xp_awards'][side] = []
        for card in _all_cards(board):
            if card['type'] != 'character' or card['id'] not in deployed_ids:
                continue
            card['battles'] += 1
            card['wins'] += int(side == winner)
            award = {
                'card_id': card['id'],
                'definition_id': card['definition_id'],
                'name': card['name'],
                'element': card['element'],
                'fallen': card['id'] in fallen_ids,
                'xp_before': card['xp'],
                'level_before': card['level'],
            }
            if card['id'] not in fallen_ids:
                old_max = card['max_health']
                card['xp'] += catalog.SURVIVAL_XP + (catalog.WIN_XP if side == winner else 0)
                card['level'] = max(card['level'], catalog.level_for_xp(card['xp']))
                card.update(catalog.stats_for_level(card['definition_id'], card['level']))
                card['health'] = min(card['max_health'], card['health'] + card['max_health'] - old_max)
            award.update(xp_after=card['xp'], xp_gained=card['xp'] - award['xp_before'], level_after=card['level'])
            awards.append(award)
    message = 'Both forts have fallen. A draw.' if winner == 'draw' else f'{winner.capitalize()} wins.'
    _log(state, 'finish', message, winner=winner, reason=reason)
    return state


def resolve_round(state, player_plan, opponent_plan):
    """Validate both plans, then resolve a full simultaneous round on a copy."""
    plans = {
        'player': validate_plan(state, 'player', player_plan),
        'opponent': validate_plan(state, 'opponent', opponent_plan),
    }
    result = deepcopy(state)
    boss = result.get('boss')
    attached = []
    _log(result, 'reveal', 'Both plans are revealed.', plans=deepcopy(plans))
    for side in SIDES:
        board, plan = result['sides'][side], plans[side]
        hand = {card['id']: card for card in board['hand']}
        played_ids = set()
        for placement in plan['placements']:
            card = hand[placement['card_id']]
            board['lanes'][placement['lane']] = card
            played_ids.add(card['id'])
            finale = {}
            if boss and boss['ability'] == 'grand_finale' and boss['active'] and side == boss['side']:
                # New arrivals join the finale already in progress.
                card['match_attack_bonus'] = card.get('match_attack_bonus', 0) + boss['amount']
                finale = {'match_attack_bonus': card['match_attack_bonus']}
            _log(
                result,
                'place',
                f'{card["name"]} enters lane {placement["lane"] + 1}.',
                side=side,
                card_id=card['id'],
                card_name=card['name'],
                lane=placement['lane'],
                health_after=card['health'],
                **finale,
            )
        characters = {card['id']: card for card in board['lanes'] if card is not None}
        character_lanes = {card['id']: lane for lane, card in enumerate(board['lanes']) if card is not None}
        for attachment in plan['items']:
            item = hand[attachment['card_id']]
            target_id = attachment['target_id']
            attached.append((side, item, characters[target_id], character_lanes[target_id]))
            played_ids.add(item['id'])
            board['spent'].append(item)
            result['consumed_ids'].append(item['id'])
        board['hand'] = [card for card in board['hand'] if card['id'] not in played_ids]
        for lane, card in enumerate(board['lanes']):
            if card is None:
                continue
            order = plan['orders'][card['id']]
            card['last_order'] = order
            if order == 'retreat':
                board['bench'].append(card)
                board['lanes'][lane] = None
                _log(
                    result,
                    'retreat',
                    f'{card["name"]} retreats safely to the bench.',
                    side=side,
                    card_id=card['id'],
                    card_name=card['name'],
                    lane=lane,
                    health_before=card['health'],
                    health_after=card['health'],
                )
            elif order == 'guard':
                _log(
                    result,
                    'guard',
                    f'{card["name"]} guards this round.',
                    side=side,
                    card_id=card['id'],
                    card_name=card['name'],
                    lane=lane,
                )
    for item_type in ('heal', 'shield', 'boost'):
        for side, item, target, lane in attached:
            if item['item_type'] != item_type:
                continue
            amount = item['amount']
            health_before = target['health']
            if item_type == 'heal':
                amount = min(amount, target['max_health'] - target['health'])
                target['health'] += amount
            elif item_type == 'shield':
                target['round_shield'] = amount
            else:
                target['round_boost'] = amount
            _log(
                result,
                'item',
                f'{item["name"]} used on {target["name"]}.',
                side=side,
                card_id=item['id'],
                card_name=item['name'],
                target_id=target['id'],
                target_name=target['name'],
                target_side=side,
                target_type='character',
                lane=lane,
                item_type=item_type,
                amount=amount,
                health_before=health_before,
                health_after=target['health'],
            )
    for side in SIDES:
        for lane, card in enumerate(result['sides'][side]['lanes']):
            if card is not None and card['last_order'] == 'rest':
                health_before = card['health']
                healed = min(2 if card.get('ability') == 'rest_two' else 1, card['max_health'] - card['health'])
                card['health'] += healed
                _log(
                    result,
                    'rest',
                    f'{card["name"]} rests and recovers {healed} health.'
                    if healed
                    else f'{card["name"]} rests at full health.',
                    side=side,
                    card_id=card['id'],
                    card_name=card['name'],
                    target_id=card['id'],
                    target_name=card['name'],
                    target_side=side,
                    target_type='character',
                    lane=lane,
                    amount=healed,
                    health_before=health_before,
                    health_after=card['health'],
                )
    attacks = []
    # A character hit twice in one round shares a single Ward between the hits.
    shields = {}

    def mitigate(raw_damage, defender, barrier=0):
        damage = raw_damage - barrier
        guard_prevented = shield_absorbed = 0
        if defender is not None:
            if defender['last_order'] == 'guard':
                guarded_damage = (damage + 1) // 2
                guard_prevented = damage - guarded_damage
                damage = guarded_damage
            remaining = shields.get(defender['id'], defender.get('round_shield', 0))
            shield_absorbed = min(damage, remaining)
            shields[defender['id']] = remaining - shield_absorbed
            damage -= shield_absorbed
        return damage, guard_prevented, shield_absorbed

    for side in SIDES:
        for lane, attacker in enumerate(result['sides'][side]['lanes']):
            if attacker is None or attacker['last_order'] != 'attack':
                continue
            target_board = result['sides'][_other(side)]
            defender = target_board['lanes'][lane]
            raw_damage = _damage(attacker, defender)
            barrier = 0
            if boss and boss['ability'] == 'orbital_barrier' and side != boss['side'] and lane == boss['lane']:
                barrier = min(raw_damage, boss['amount'])
            damage, guard_prevented, shield_absorbed = mitigate(raw_damage, defender, barrier)
            details = {
                'raw_damage': raw_damage,
                'element_bonus': raw_damage - _damage(attacker),
                'card_element': attacker['element'],
                'target_element': defender['element'] if defender is not None else None,
                'guarded': defender is not None and defender['last_order'] == 'guard',
                'guard_prevented': guard_prevented,
                'shield_absorbed': shield_absorbed,
                **({'barrier_prevented': barrier} if barrier else {}),
            }
            attacks.append((side, attacker, defender, target_board, lane, damage, details))
    if boss and boss['ability'] == 'neural_surge' and boss['surging']:
        target_board = result['sides'][_other(boss['side'])]
        lane, defender = surge_target(target_board)
        if defender is not None:
            damage, guard_prevented, shield_absorbed = mitigate(boss['amount'], defender)
            details = {
                'source_type': 'fort',
                'raw_damage': boss['amount'],
                'element_bonus': 0,
                'card_element': boss['element'],
                'target_element': defender['element'],
                'guarded': defender['last_order'] == 'guard',
                'guard_prevented': guard_prevented,
                'shield_absorbed': shield_absorbed,
            }
            attacks.append((boss['side'], None, defender, target_board, lane, damage, details))
    # All attack values and targets are snapshotted before anyone takes damage.
    for side, attacker, defender, target_board, lane, damage, details in attacks:
        if defender is None:
            health_before = target_board['fort']
            target_board['fort'] = max(0, target_board['fort'] - damage)
            health_after = target_board['fort']
            target_name, target_id = 'the enemy fort', None
        else:
            health_before = defender['health']
            defender['health'] = max(0, defender['health'] - damage)
            health_after = defender['health']
            target_name, target_id = defender['name'], defender['id']
        # A fort-sourced boss strike has no attacking card.
        source_name = attacker['name'] if attacker else boss['name']
        _log(
            result,
            'attack',
            f'{source_name} {"hits" if attacker else "strikes"} {target_name} for {damage}.',
            side=side,
            card_id=attacker['id'] if attacker else None,
            card_name=source_name,
            target_id=target_id,
            target_name=target_name if defender is not None else 'Fort',
            target_side=_other(side),
            target_type='character' if defender is not None else 'fort',
            lane=lane,
            amount=damage,
            health_before=health_before,
            health_after=health_after,
            health_lost=health_before - health_after,
            **details,
        )
    deaths = 0
    for side in SIDES:
        board = result['sides'][side]
        for lane, card in enumerate(board['lanes']):
            if card is not None and card['health'] <= 0:
                deaths += 1
                board['fallen'].append(card)
                board['lanes'][lane] = None
                _log(
                    result,
                    'death',
                    f'{card["name"]} falls.',
                    side=side,
                    card_id=card['id'],
                    card_name=card['name'],
                    lane=lane,
                    health_after=0,
                    starter=card['starter'],
                )
    for side in SIDES:
        for lane, card in enumerate(result['sides'][side]['lanes']):
            if card is not None and card.get('ability') == 'death_attack' and deaths:
                card['match_attack_bonus'] = card.get('match_attack_bonus', 0) + deaths
                _log(
                    result,
                    'ability',
                    f'{card["name"]} gains {deaths} Attack for this match.',
                    side=side,
                    card_id=card['id'],
                    card_name=card['name'],
                    lane=lane,
                    amount=deaths,
                )
        for card in _all_cards(result['sides'][side]):
            card.pop('round_boost', None)
            card.pop('round_shield', None)
    if result['round'] >= catalog.FATIGUE_ROUND:
        damage = result['round'] - catalog.FATIGUE_ROUND + 1
        targets = []
        for side in SIDES:
            health_before = result['sides'][side]['fort']
            result['sides'][side]['fort'] = max(0, result['sides'][side]['fort'] - damage)
            targets.append(
                {
                    'target_side': side,
                    'target_type': 'fort',
                    'target_name': 'Fort',
                    'health_before': health_before,
                    'health_after': result['sides'][side]['fort'],
                }
            )
        _log(
            result,
            'fatigue',
            f'The siege deals {damage} damage to both forts.',
            amount=damage,
            targets=targets,
            health_lost_by_side={
                target['target_side']: target['health_before'] - target['health_after'] for target in targets
            },
        )
    fallen_forts = [side for side in SIDES if result['sides'][side]['fort'] <= 0]
    if fallen_forts:
        winner = 'draw' if len(fallen_forts) == 2 else _other(fallen_forts[0])
        return _finish(result, winner, 'fort_destroyed')
    if (
        boss
        and boss['ability'] == 'grand_finale'
        and not boss['active']
        and result['sides'][boss['side']]['fort'] <= boss['threshold']
    ):
        boss['active'] = True
        empowered = []
        for card in result['sides'][boss['side']]['lanes']:
            if card is not None:
                card['match_attack_bonus'] = card.get('match_attack_bonus', 0) + boss['amount']
                empowered.append(card['id'])
        _log(
            result,
            'boss',
            f'{boss["name"]}! Every enemy character gains +{boss["amount"]} Attack for the rest of the battle.',
            side=boss['side'],
            ability=boss['ability'],
            card_name=boss['name'],
            amount=boss['amount'],
            card_ids=empowered,
        )
    result['round'] += 1
    result['energy'] = min(result['round'], catalog.MAX_ENERGY)
    _prepare_boss_round(result)
    for side in SIDES:
        board = result['sides'][side]
        if board['deck']:
            board['hand'].append(board['deck'].pop(0))
    _log(result, 'round', f'Round {result["round"]}: {result["energy"]} energy per side.')
    return result


def concede(state, side='player'):
    _other(side)
    if state.get('status') != 'active':
        raise PlanError('This match has already finished.')
    return _finish(deepcopy(state), _other(side), 'conceded')


def collection_updates(state, side='player'):
    """Authoritative persistence snapshot, safe after any round or concession.

    Characters always remain fully healthy in the collection. Battle damage
    exists only in match state; spent items stay consumed. Match-only buffs are
    removed. The engine grants no coins or replacement items; victory coins are
    a service-level ledger credit.
    """
    _other(side)
    board = state['sides'][side]
    consumed = [card['id'] for card in board['spent']]
    removed = set(consumed)
    cards = []
    for original in _all_cards(board):
        if original['id'] in removed:
            continue
        card = deepcopy(original)
        for field in ('match_attack_bonus', 'round_boost', 'round_shield', 'last_order'):
            card.pop(field, None)
        if card['type'] == 'character':
            card['health'] = card['max_health']
        cards.append(card)
    return {'cards': cards, 'destroyed_ids': [], 'consumed_ids': consumed}


def public_state(state, side='player', *, include_remaining_deck=False):
    """A safe perspective; live owners may inspect their unordered draw pile.

    The opt-in belongs only to authenticated live-match responses. AI views,
    replay snapshots and finished reviews keep both draw piles hidden.
    """
    opponent = _other(side)
    # A replay is stored from the human perspective. Never copy it into an AI
    # perspective or a later replay snapshot, where it could leak the human hand.
    result = deepcopy({key: value for key, value in state.items() if not key.startswith('_')})
    for current_side in SIDES:
        board = result['sides'][current_side]
        board['hand_count'], board['deck_count'] = len(board['hand']), len(board['deck'])
        board.pop('remaining_deck', None)
        if include_remaining_deck and state.get('status') == 'active' and current_side == side:
            # Include the unique ID as a final tiebreaker: a stable sort must not
            # preserve draw order among duplicate definitions or equal levels.
            board['remaining_deck'] = sorted(
                board['deck'],
                key=lambda card: (card['play_cost'], card['name'].casefold(), card.get('level', 1), card['id']),
            )
        del board['deck']
        if current_side == opponent:
            del board['hand']
        # Fallen/spent copies are match history, never a reusable discard pile.
        for card in _all_public_cards(board):
            if card['type'] == 'character':
                card['effective_attack'] = card['attack'] + card.get('match_attack_bonus', 0)
    return catalog.normalize_display_names(result)


def _all_public_cards(board):
    for zone in ('hand', 'lanes', 'bench', 'fallen', 'spent', 'remaining_deck'):
        yield from (card for card in board.get(zone, []) if card is not None)


def heuristic_plan(state, side='opponent'):
    """Legal AI planning from its own cards and public enemy board only."""
    opponent = _other(side)
    if state.get('status') != 'active':
        raise PlanError('This match has already finished.')
    own, enemy = state['sides'][side], state['sides'][opponent]
    energy = min(state['round'], catalog.MAX_ENERGY)
    lanes = list(own['lanes'])
    plan = {'placements': [], 'items': [], 'orders': {}}
    available = sorted(
        (card for card in own['hand'] if card['type'] == 'character'),
        key=lambda c: (c['play_cost'], -c['attack'], c['id']),
    )
    for lane in sorted(
        range(catalog.LANE_COUNT), key=lambda i: -(enemy['lanes'][i]['attack'] if enemy['lanes'][i] else 0)
    ):
        if lanes[lane] is not None:
            continue
        affordable = [card for card in available if card['play_cost'] <= energy]
        if not affordable:
            continue
        threat = enemy['lanes'][lane]
        if threat:
            card = max(
                affordable,
                key=lambda c: (c['health'] > _damage(threat, c), c['health'] + c['attack'] - c['play_cost']),
            )
        else:
            card = max(affordable, key=lambda c: (c['attack'] / (c['play_cost'] + c['attack_cost']), -c['play_cost']))
        # Retain attack energy once a board is established.
        if any(lanes) and energy - card['play_cost'] < min(c['attack_cost'] for c in lanes if c):
            continue
        plan['placements'].append({'card_id': card['id'], 'lane': lane})
        energy -= card['play_cost']
        lanes[lane] = card
        available.remove(card)
    virtual = deepcopy(lanes)
    used_slots = set()
    for item in sorted(
        (c for c in own['hand'] if c['type'] == 'item'),
        key=lambda c: {'heal': 0, 'shield': 1, 'boost': 2}[c['item_type']],
    ):
        if energy < item['play_cost']:
            continue
        candidates = []
        for lane, card in enumerate(virtual):
            if card is None or (card['id'], item['item_type']) in used_slots:
                continue
            threat = enemy['lanes'][lane]
            if item['item_type'] == 'heal':
                benefit = min(item['amount'], card['max_health'] - card['health'])
            elif item['item_type'] == 'shield':
                benefit = (
                    min(item['amount'], _damage(threat, card))
                    if threat and _damage(threat, card) >= card['health']
                    else 0
                )
            else:
                benefit = (
                    item['amount']
                    if energy >= item['play_cost'] + card['attack_cost']
                    and (not threat or _damage(card, threat) < threat['health'])
                    else 0
                )
            if benefit > 0:
                candidates.append((benefit * (card['attack'] + card['health']), lane, card))
        if not candidates:
            continue
        _, lane, target = max(candidates, key=lambda entry: entry[0])
        plan['items'].append({'card_id': item['id'], 'target_id': target['id']})
        used_slots.add((target['id'], item['item_type']))
        energy -= item['play_cost']
        if item['item_type'] == 'heal':
            target['health'] = min(target['max_health'], target['health'] + item['amount'])
        else:
            target['round_shield' if item['item_type'] == 'shield' else 'round_boost'] = item['amount']
    for lane in sorted(range(catalog.LANE_COUNT), key=lambda i: -(virtual[i]['attack'] if virtual[i] else 0)):
        card, threat = virtual[lane], enemy['lanes'][lane]
        if card is None:
            continue
        order = 'rest'
        incoming = max(0, _damage(threat, card) - card.get('round_shield', 0)) if threat else 0
        outgoing = _damage(card, threat)
        favorable = not threat or outgoing >= threat['health'] or incoming < card['health']
        if card['attack_cost'] <= energy and favorable:
            order = 'attack'
            energy -= card['attack_cost']
        elif incoming >= card['health']:
            guarded = max(0, (_damage(threat, card) + 1) // 2 - card.get('round_shield', 0))
            if energy >= 1 and guarded < card['health']:
                order = 'guard'
                energy -= 1
            # Otherwise hold the lane and Rest. Retreat permanently benches the
            # blocker before targets are chosen, exposing the fort immediately.
            # Rest can save a wounded unit; even a falling blocker absorbs this
            # round's hit. AI cards have no persistent survival XP to protect.
        plan['orders'][card['id']] = order
    validate_plan(state, side, plan)
    return plan
