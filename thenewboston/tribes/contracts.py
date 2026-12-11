"""The job board: work that players and countries post for anyone in the tournament to do.

A job asks for goods and names the TNB it pays for them: "Supply 500 lumber" for 250 TNB. Whoever posts it pays the
whole reward up front, from their own wallet or from their country's treasury, and the tournament holds it until it
is earned. Nobody has to trust anybody: the reward is there before the first delivery, and it cannot be spent on
anything else.

Every delivery is paid the moment it arrives, in proportion to what it brought. Delivering 120 of 500 lumber earns
120/500 of the reward, and the goods go straight to whoever posted the job: their pack, or their country's warehouse
or food store. TNB has no fractions, so a job keeps a running total for each of its goods: what has been paid is
always the earned share of the reward rounded down, and the delivery that completes the goods is paid the rest. A
delivery too small to earn 1 TNB is refused rather than taken for nothing.

A job closes when everything it asked for has arrived. Its poster can take it down before that and gets back
whatever has not been earned, and so does every job still open when the tournament ends.

Called with the tournament locked, like the market. Jobs are kept in the tournament state under `contracts`: "job"
already names a player's queued work there.
"""

from rest_framework.exceptions import PermissionDenied, ValidationError

from . import wording
from .rules import CONTRACT_LIMIT, CONTRACT_LINES, CONTRACT_TITLE, TRADE_ITEMS

CONTRACT_ACTIONS = {'post_contract', 'deliver_contract', 'cancel_contract'}
OPEN = 'open'
# Everything it asked for was delivered
COMPLETED = 'completed'
# Its poster took it down
CANCELLED = 'cancelled'
# The tournament ended first
ENDED = 'ended'
# How many closed jobs travel with the open ones, the latest first to close
CLOSED_SHOWN = 30
CLOSED = 'This job has closed.'


def unpaid(contract):
    """The TNB a job still holds for goods that have not arrived. A closed job holds nothing."""
    if contract['status'] != OPEN:
        return 0
    return sum(line['reward'] - line['paid'] for line in contract['lines'])


def held(state):
    """All the TNB the job board holds in a tournament."""
    return sum(unpaid(contract) for contract in state.get('contracts', []))


def payment(line, quantity):
    """What delivering this many more of a job's goods pays: the earned share of the reward, less what was paid."""
    return line['reward'] * (line['delivered'] + quantity) // line['quantity'] - line['paid']


def least(line):
    """The smallest delivery of a job's goods that earns at least 1 TNB."""
    return -(-(line['paid'] + 1) * line['quantity'] // line['reward']) - line['delivered']


def _title(lines):
    """What a job is called when its poster gave it no name: "Supply 500 lumber"."""
    if len(lines) == 1:
        return f'Supply {wording.amount(lines[0]["item"], lines[0]["quantity"])}'
    names = [wording.plural(line['item']) for line in lines]
    if len(names) > 3:
        return f'Supply {", ".join(names[:2])} and {len(names) - 2} more goods'
    return f'Supply {", ".join(names[:-1])} and {names[-1]}'


def _lines(data):
    from .services import _choice, _integer

    rows = data.get('lines')
    if not isinstance(rows, list) or not 1 <= len(rows) <= CONTRACT_LINES or not all(isinstance(x, dict) for x in rows):
        raise ValidationError(f'A job asks for 1–{CONTRACT_LINES} kinds of goods.')
    lines = []
    for row in rows:
        item = _choice(row, 'item', TRADE_ITEMS)
        if any(line['item'] == item for line in lines):
            raise ValidationError('A job lists each kind of goods once.')
        lines.append(
            {
                'item': item,
                'quantity': _integer(row, 'quantity', maximum=1_000_000),
                'reward': _integer(row, 'reward'),
                'delivered': 0,
                'paid': 0,
            }
        )
    return lines


def _home(state, contract):
    """The country whose record a job is written in: the one that posted it, or where its poster lives now."""
    from .services import _find, _tribe

    if contract['account'] == 'tribe':
        return _find(state['tribes'], contract['tribe_id'], 'Country')
    return _tribe(state, contract['user_id'], required=False)


def _post(tournament, tribe, user, data, now):
    from .services import _choice, _id, _log, _pay, _text, _wallets

    state = tournament.state
    account = _choice(data, 'account', ('personal', 'tribe'), 'personal')
    lines = _lines(data)
    title = ' '.join(_text(data, 'title', CONTRACT_TITLE).split()) or _title(lines)
    contracts = state.setdefault('contracts', [])
    if sum(row['user_id'] == user.pk and row['status'] == OPEN for row in contracts) >= CONTRACT_LIMIT:
        raise ValidationError(f'You may have at most {CONTRACT_LIMIT} open jobs.')
    reward = sum(line['reward'] for line in lines)
    wallets = _wallets(tournament, [user.pk]) if account == 'personal' else {}
    _pay(tournament, tribe, user.pk, account, reward, wallets, 'contract_escrow')
    contracts.append(
        {
            'id': _id(state),
            'title': title,
            'user_id': user.pk,
            'username': user.username,
            'tribe_id': tribe['id'],
            'account': account,
            'lines': lines,
            'suppliers': [],
            'status': OPEN,
            'created_at': now.isoformat(),
            'closed_at': None,
            'refunded': 0,
        }
    )
    wants = wording.goods({line['item']: line['quantity'] for line in lines})
    _log(
        tournament,
        tribe['id'],
        user.pk,
        f'posted the job “{title}” on the job board: {wording.tnb(reward)} for {wants}, '
        f'set aside from {wording.purse(account)}.',
        'market',
    )


def _deliver(tournament, tribe, user, data, now):
    from . import services
    from .services import _choice, _credit, _find, _integer, _inventory, _items, _log, _wallets

    state = tournament.state
    contract = _find(state.get('contracts', []), _integer(data, 'contract_id'), 'Job')
    if contract['status'] != OPEN:
        raise ValidationError(CLOSED)
    item = _choice(data, 'item', [line['item'] for line in contract['lines']])
    line = next(row for row in contract['lines'] if row['item'] == item)
    left = line['quantity'] - line['delivered']
    if not left:
        raise ValidationError(f'This job has all the {wording.plural(item)} it asked for.')
    quantity = _integer(data, 'quantity', maximum=left)
    account = _choice(data, 'account', ('personal', 'tribe'), 'personal')
    if contract['account'] == 'personal' and contract['user_id'] == user.pk:
        raise ValidationError('You cannot deliver to your own job.')
    # A country's citizens may work for it and be paid by it, each from their own pack. Its own stores cannot.
    if contract['account'] == 'tribe' and account == 'tribe' and contract['tribe_id'] == tribe['id']:
        raise ValidationError('Your country’s stores cannot fill your country’s own job. Deliver from your pack.')
    earned = payment(line, quantity)
    if earned < 1:
        raise ValidationError(
            f'{wording.amount(item, quantity).capitalize()} is too little to be paid for. '
            f'Deliver at least {wording.amount(item, least(line))}.'
        )
    owner = _find(state['tribes'], contract['tribe_id'], 'Country')
    _items(_inventory(state, tribe, user.pk, account), item, -quantity, wording.store(account, item, 'your'))
    services._deliver(tournament, owner, contract['user_id'], contract['account'], item, quantity)
    wallets = _wallets(tournament, [user.pk]) if account == 'personal' else {}
    _credit(tournament, tribe, user.pk, account, earned, wallets, 'contract_payment')
    line['delivered'] += quantity
    line['paid'] += earned
    supplier = next(
        (
            row
            for row in contract['suppliers']
            if (row['user_id'], row['account'], row['item']) == (user.pk, account, item)
        ),
        None,
    )
    if supplier is None:
        supplier = {'user_id': user.pk, 'username': user.username, 'account': account, 'item': item}
        supplier.update(quantity=0, paid=0)
        contract['suppliers'].append(supplier)
    supplier.update(
        tribe_id=tribe['id'],
        username=user.username,
        quantity=supplier['quantity'] + quantity,
        paid=supplier['paid'] + earned,
    )
    goods, pay, title = wording.amount(item, quantity), wording.tnb(earned), contract['title']
    shared = contract['account'] == 'tribe'
    home = _home(state, contract)
    poster = owner['name'] if shared else contract['username']
    reward = f'earned the treasury {pay}' if account == 'tribe' else f'was paid {pay}'
    _log(
        tournament,
        tribe['id'],
        user.pk,
        f'delivered {goods} from {wording.store(account, item)} for {poster}’s job “{title}” and {reward}.',
        'market',
    )
    # Whoever posted the job reads about it too
    if home and home['id'] != tribe['id']:
        whose = 'the country’s' if shared else f'{contract["username"]}’s'
        mirror = f'delivered {goods} for {whose} job “{title}” and was paid {pay} of its reward.'
        _log(tournament, home['id'], user.pk, mirror, 'market')
    if all(row['delivered'] == row['quantity'] for row in contract['lines']):
        contract.update(status=COMPLETED, closed_at=now.isoformat())
        if home:
            paid = wording.tnb(sum(row['reward'] for row in contract['lines']))
            _log(
                tournament,
                home['id'],
                None,
                f'The job “{title}” is complete. Everything it asked for was delivered and its {paid} is paid out.',
                'market',
            )


def _cancel(tournament, tribe, user, data, now):
    from .services import _credit, _find, _integer, _log, _wallets

    state = tournament.state
    contract = _find(state.get('contracts', []), _integer(data, 'contract_id'), 'Job')
    if contract['status'] != OPEN:
        raise ValidationError(CLOSED)
    if contract['account'] == 'personal':
        if contract['user_id'] != user.pk:
            raise PermissionDenied('Only the player who posted a job may take it down.')
    elif not tribe or contract['tribe_id'] != tribe['id']:
        raise PermissionDenied('Only a current citizen of the country may take down its job.')
    owner = _find(state['tribes'], contract['tribe_id'], 'Country')
    refund = unpaid(contract)
    contract.update(status=CANCELLED, closed_at=now.isoformat(), refunded=refund)
    wallets = _wallets(tournament, [contract['user_id']]) if contract['account'] == 'personal' else {}
    _credit(tournament, owner, contract['user_id'], contract['account'], refund, wallets, 'contract_refund')
    back = f'The {wording.tnb(refund)} it had not paid out went back to {wording.purse(contract["account"])}.'
    _log(
        tournament,
        (_home(state, contract) or owner)['id'],
        user.pk,
        f'took the job “{contract["title"]}” off the job board. {back}',
        'market',
    )


def contract_action(tournament, tribe, user, action, data, now):
    if action == 'post_contract':
        _post(tournament, tribe, user, data, now)
    elif action == 'deliver_contract':
        _deliver(tournament, tribe, user, data, now)
    else:
        _cancel(tournament, tribe, user, data, now)


def settle(tournament, refunds):
    """Close every job still open when the tournament ends. What it had not paid out goes back where it came from:
    into the treasury, which is shared out next, or onto `refunds`, the TNB each player is owed."""
    from .services import _find

    for contract in tournament.state.get('contracts', []):
        if contract['status'] != OPEN:
            continue
        refund = unpaid(contract)
        if contract['account'] == 'tribe':
            _find(tournament.state['tribes'], contract['tribe_id'], 'Country')['treasury'] += refund
        else:
            refunds[contract['user_id']] = refunds.get(contract['user_id'], 0) + refund
        contract.update(status=ENDED, closed_at=tournament.ends_at.isoformat(), refunded=refund)


def public(state, request=None):
    """The job board as everyone sees it: every open job, and the latest that closed. Nothing about a job is private."""
    from .services import _avatars

    rows = state.get('contracts', [])
    closed = [row for row in rows if row['status'] != OPEN]
    closed.sort(key=lambda row: (row['closed_at'], row['id']))
    shown = [row for row in rows if row['status'] == OPEN] + closed[-CLOSED_SHOWN:]
    people = {row['user_id'] for row in shown} | {s['user_id'] for row in shown for s in row['suppliers']}
    avatars = _avatars(people, request)
    return [
        {
            **row,
            'avatar': avatars.get(row['user_id']),
            'reward': sum(line['reward'] for line in row['lines']),
            'paid': sum(line['paid'] for line in row['lines']),
            'suppliers': [{**supplier, 'avatar': avatars.get(supplier['user_id'])} for supplier in row['suppliers']],
        }
        for row in sorted(shown, key=lambda row: row['id'])
    ]
