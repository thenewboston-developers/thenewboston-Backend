"""Server-side, JSON-serializable no-limit Texas Hold'em. Only public_state is safe to send to players."""

from collections import Counter
from itertools import combinations
from random import SystemRandom

SMALL_BLIND, BIG_BLIND = 5, 10
RANKS = '23456789TJQKA'
DECK = tuple(rank + suit for rank in RANKS for suit in 'cdhs')
HANDS = (
    'High card',
    'One pair',
    'Two pair',
    'Three of a kind',
    'Straight',
    'Flush',
    'Full house',
    'Four of a kind',
    'Straight flush',
    'Royal flush',
)
RANK_NAMES = ('Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine', 'Ten', 'Jack', 'Queen', 'King', 'Ace')
RANDOM = SystemRandom()


def _straight_high(values):
    ranks = set(values)
    if 14 in ranks:
        ranks.add(1)  # Wheel
    run = previous = 0
    for rank in sorted(ranks, reverse=True):
        run = run + 1 if rank == previous - 1 else 1
        if run == 5:
            return rank + 4
        previous = rank
    return 0


def rank_hand(cards):
    """Comparable (category, tiebreakers...) for the best five of five to seven cards."""
    ranks = [RANKS.index(card[0]) + 2 for card in cards]
    suit, count = Counter(card[1] for card in cards).most_common(1)[0]
    if count >= 5:
        # At most two off-suit cards leaves no room for quads or a full house.
        suited = [rank for rank, card in zip(ranks, cards, strict=True) if card[1] == suit]
        if high := _straight_high(suited):
            return (9 if high == 14 else 8, high)
        return (5, *sorted(suited, reverse=True)[:5])

    groups = sorted(((count, rank) for rank, count in Counter(ranks).items()), reverse=True)
    values = [rank for count, rank in groups]
    if groups[0][0] == 4:
        return (7, values[0], max(values[1:]))
    if groups[0][0] == 3 and groups[1][0] >= 2:
        return (6, values[0], values[1])
    if high := _straight_high(ranks):
        return (4, high)
    if groups[0][0] == 3:
        return (3, *values[:3])
    if groups[1][0] == 2:
        return (2, *values[:2], max(values[2:]))
    if groups[0][0] == 2:
        return (1, *values[:4])
    return (0, *values[:5])


def _name(rank):
    return RANK_NAMES[rank - 2]


def _plural(rank):
    name = _name(rank)
    return f'{name}es' if name == 'Six' else f'{name}s'


def _hand_name(category, first, second):
    if category == 9:
        return 'Royal flush'
    if category in (0, 4, 5, 8):
        prefix = {0: '', 4: 'Straight, ', 5: 'Flush, ', 8: 'Straight flush, '}[category]
        return f'{prefix}{_name(first)} high'
    if category == 1:
        return f'Pair of {_plural(first)}'
    if category == 2:
        return f'Two pair, {_plural(first)} and {_plural(second)}'
    if category == 6:
        return f'Full house, {_plural(first)} full of {_plural(second)}'
    return f'{"Three" if category == 3 else "Four"} of a kind, {_plural(first)}'


def describe(cards):
    """Name the best hand in a player's two to seven cards and list the cards that make it."""
    if len(cards) < 5:
        # Before the flop there is nothing to choose between: a pocket pair or the higher card.
        first, second = sorted((RANKS.index(card[0]) + 2 for card in cards), reverse=True)
        category = int(first == second)
        return {'category': category, 'name': _hand_name(category, first, second), 'cards': list(cards)}
    best = max(combinations(cards, 5), key=rank_hand)
    category, first, *rest = rank_hand(best)
    return {'category': category, 'name': _hand_name(category, first, rest[0] if rest else None), 'cards': list(best)}


def _clockwise(size, after):
    return [(after + step) % size for step in range(1, size + 1)]


def _pay(player, amount):
    player['stack'] -= amount
    player['bet'] += amount
    player['committed'] += amount


def deal(stacks, dealer=0):
    """Start with the first occupied seat at or after dealer. Empty stacks sit out."""
    if not 2 <= len(stacks) <= 6 or any(type(stack) is not int or stack < 0 for stack in stacks):
        raise ValueError('A table needs two to six seats with whole, nonnegative chip counts.')
    active = [i for i in _clockwise(len(stacks), dealer - 1) if stacks[i]]
    if len(active) < 2:
        raise ValueError('At least two players need chips.')

    dealer = active[0]
    small, big = active[:2] if len(active) == 2 else active[1:3]
    deck = list(DECK)
    RANDOM.shuffle(deck)
    seats = [
        {
            'stack': stack,
            'start': stack,
            'bet': 0,
            'committed': 0,
            'folded': stack == 0,
            'cards': [],
            'last_action': None,
            'acted_at': None,
        }
        for stack in stacks
    ]
    for _ in range(2):
        for i in active[1:] + [dealer]:
            seats[i]['cards'].append(deck.pop())
    log = []
    for i, blind, label in ((small, SMALL_BLIND, 'Small blind'), (big, BIG_BLIND, 'Big blind')):
        _pay(seats[i], min(stacks[i], blind))
        seats[i]['last_action'] = f'{label} · {seats[i]["bet"]}'
        log.append({'seat': i, 'action': label.lower().replace(' ', '_'), 'amount': seats[i]['bet']})
    state = {
        'street': 'preflop',
        'dealer': dealer,
        'small_blind': small,
        'big_blind': big,
        'board': [],
        'deck': deck,
        'seats': seats,
        'current_bet': BIG_BLIND,
        'min_raise': BIG_BLIND,
        'winners': [],
        # Public record of the hand in order, so a table can show what happened between two reads.
        'log': log,
    }
    _advance(state, big)
    return state


def next_hand(state):
    if state['street'] != 'complete':
        raise ValueError('Finish the current hand first.')
    stacks = [seat['stack'] for seat in state['seats']]
    dealer = state['dealer'] + 1
    # On the transition to heads-up, avoid making a surviving big blind post twice in a row.
    if sum(bool(stack) for stack in stacks) == 2 and stacks[state['big_blind']]:
        dealer = state['big_blind']
    return deal(stacks, dealer)


def _legal(state):
    seats = state['seats']
    player = seats[state['turn']]
    current = state['current_bet']
    call = min(current - player['bet'], player['stack'])
    maximum = player['bet'] + player['stack']
    # Cumulative short all-ins can reopen betting, measured from this player's last action.
    reopened = player['acted_at'] is None or current - player['acted_at'] >= state['min_raise']
    can_raise = (
        maximum > current
        and reopened
        and any(seat is not player and not seat['folded'] and seat['stack'] for seat in seats)
    )
    return {
        'fold': True,
        'check': call == 0,
        'call': call,
        'min_raise_to': min(maximum, current + state['min_raise']) if can_raise else None,
        'max_raise_to': maximum if can_raise else None,
    }


def act(state, seat, action, amount=None):
    """Apply one legal action in place. A raise amount includes chips already bet on this street."""
    if type(seat) is not int or seat != state['turn']:
        raise ValueError('It is not your turn.')
    player = state['seats'][seat]
    legal = _legal(state)
    if action != 'raise' and amount is not None:
        raise ValueError('Only a raise takes an amount.')
    before = player['bet']
    move = action
    if action == 'fold':
        player['folded'] = True
        player['last_action'] = 'Fold'
    elif action == 'check' and legal['check']:
        player['last_action'] = 'Check'
    elif action == 'call' and legal['call']:
        _pay(player, legal['call'])
        player['last_action'] = f'Call {legal["call"]}'
    elif action == 'raise':
        if (
            type(amount) is not int
            or legal['min_raise_to'] is None
            or not legal['min_raise_to'] <= amount <= legal['max_raise_to']
        ):
            raise ValueError('Choose a legal bet or raise amount.')
        verb = 'Raise to' if state['current_bet'] else 'Bet'
        move = 'raise' if state['current_bet'] else 'bet'
        _pay(player, amount - player['bet'])
        player['last_action'] = f'{verb} {amount}'
        state['min_raise'] = max(state['min_raise'], amount - state['current_bet'])
        state['current_bet'] = amount
    else:
        raise ValueError('That action is unavailable.')
    player['acted_at'] = state['current_bet']
    # Tables dealt before the record existed carry on without one.
    state.setdefault('log', []).append(
        {
            'seat': seat,
            'action': move,
            'amount': player['bet'] - before,
            'to': player['bet'],
        }
    )
    _advance(state, seat)


def _advance(state, after):
    """Find the next decision, automatically running out the board if all action is closed."""
    seats = state['seats']
    live = [i for i, seat in enumerate(seats) if not seat['folded']]
    active = [i for i in live if seats[i]['stack']]
    while len(live) > 1:
        if len(active) == 1:
            # No opponents left to bet into. Only an outstanding call can require a decision.
            state['current_bet'] = max(seats[i]['bet'] for i in live)
        for i in _clockwise(len(seats), after):
            if i in active and (
                seats[i]['bet'] < state['current_bet'] or (len(active) > 1 and seats[i]['acted_at'] is None)
            ):
                state['turn'] = i
                return
        if state['street'] == 'river':
            break
        state['street'] = {'preflop': 'flop', 'flop': 'turn', 'turn': 'river'}[state['street']]
        state['deck'].pop()  # Burn one card before each street.
        cards = [state['deck'].pop() for _ in range(3 if state['street'] == 'flop' else 1)]
        state['board'].extend(cards)
        state.setdefault('log', []).append({'street': state['street'], 'cards': cards})
        state['min_raise'] = BIG_BLIND
        state['current_bet'] = 0
        after = state['dealer']
        for seat in seats:
            seat.update(bet=0, acted_at=None)
            if not seat['folded'] and seat['stack']:
                seat['last_action'] = None
    _settle(state, live)


def _settle(state, live):
    seats = state['seats']
    # Excess no one matched is a refund, never a side pot or a win.
    largest, second = sorted(seats, key=lambda seat: seat['committed'], reverse=True)[:2]
    refund = largest['committed'] - second['committed']
    largest['committed'] -= refund
    largest['stack'] += refund
    if refund:
        seat = next(i for i, player in enumerate(seats) if player is largest)
        state.setdefault('log', []).append({'seat': seat, 'action': 'refund', 'amount': refund})
    ranks = {i: rank_hand(seats[i]['cards'] + state['board']) for i in live} if len(live) > 1 else {}
    payouts = Counter()
    previous = 0
    # Split only at live stacks. Folded chips add to the pots without creating extra odd chips.
    for cap in sorted({seats[i]['committed'] for i in live}):
        pot = sum(max(0, min(cap, seat['committed']) - previous) for seat in seats)
        eligible = [i for i in live if seats[i]['committed'] >= cap]
        best = max(ranks.get(i, ()) for i in eligible)
        winners = [i for i in _clockwise(len(seats), state['dealer']) if i in eligible and ranks.get(i, ()) == best]
        share, odd = divmod(pot, len(winners))
        for index, i in enumerate(winners):
            payouts[i] += share + (index < odd)
        previous = cap

    for i, amount in payouts.items():
        seats[i]['stack'] += amount
        state['winners'].append({'seat': i, 'amount': amount, 'hand': HANDS[ranks[i][0]] if ranks else None})
    for seat in seats:
        seat['bet'] = 0
    state.update(street='complete', turn=None, current_bet=0)


def public_state(state, viewer):
    """Project the hand onto an explicit allowlist. Folded cards stay private even at showdown."""
    seats = state['seats']
    showdown = state['street'] == 'complete' and sum(not seat['folded'] for seat in seats) > 1
    result = {
        key: state[key]
        for key in ('street', 'dealer', 'small_blind', 'big_blind', 'turn', 'board', 'current_bet', 'winners')
    }
    result['pot'] = sum(seat['committed'] for seat in seats)
    result['legal'] = _legal(state) if viewer is not None and viewer == state['turn'] else None
    result['log'] = state.get('log')
    result['seats'] = []
    for i, seat in enumerate(seats):
        player = {key: seat[key] for key in ('stack', 'bet', 'committed', 'folded', 'last_action')}
        player['start'] = seat.get('start')
        player['cards'] = seat['cards'] if i == viewer or (showdown and not seat['folded']) else []
        # Only ever describes cards this viewer is already shown.
        player['hand'] = describe(player['cards'] + state['board']) if player['cards'] else None
        result['seats'].append(player)
    return result


def bot_action(state):
    """Estimate equity against random hands using only this player's view and the public board."""
    view = public_state(state, state['turn'])
    legal = view['legal']
    if not legal:
        raise ValueError('No player has a turn.')
    board = view['board']
    cards = view['seats'][view['turn']]['cards']
    unseen = [card for card in DECK if card not in board and card not in cards]
    opponents = sum(not seat['folded'] for seat in view['seats']) - 1
    equity = 0
    samples = 32
    for _ in range(samples):
        draw = RANDOM.sample(unseen, 5 - len(board) + 2 * opponents)
        runout = board + draw[2 * opponents :]
        ours = rank_hand(cards + runout)
        others = [rank_hand(draw[i : i + 2] + runout) for i in range(0, 2 * opponents, 2)]
        if ours >= max(others):
            equity += 1 / (1 + others.count(ours))
    equity /= samples

    call = legal['call']
    pot = view['pot'] + call
    roll = RANDOM.random()
    if legal['min_raise_to'] and (roll < 0.04 or (equity > 1 / (opponents + 1) + 0.12 and roll < 0.65)):
        target = view['current_bet'] + pot * RANDOM.choice((1, 2, 3)) // 3
        return 'raise', min(legal['max_raise_to'], max(legal['min_raise_to'], target))
    if not call:
        return 'check', None
    if equity < call / pot and roll > 0.12:
        return 'fold', None
    return 'call', None
