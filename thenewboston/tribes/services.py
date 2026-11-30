"""Authoritative Tribes state machine.

Tournament -> Wallet (sorted owner IDs) is the lock order. Each tournament has
its own lock; shared wallet row locks prevent spending across games twice.
Every real TNB movement has a permanent ledger entry and conservation is checked
before committing. Clients never supply balances, rates, output, or combat scores.
"""

import copy
import hashlib
import json
import logging
import math
import random
from datetime import timedelta
from uuid import UUID

from django.core.exceptions import ValidationError as ModelValidationError
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from thenewboston.currencies.models import Currency
from thenewboston.general.utils.image import process_image, validate_image_dimensions
from thenewboston.product_analytics.events import safely_record
from thenewboston.product_analytics.tribes import (
    record_action,
    record_completed_work,
    record_rejection,
    record_roster_change,
)
from thenewboston.users.models import User
from thenewboston.wallets.models import Wallet

from .balance import allowance_snapshot, balance_for, consume_allowance, validate_balance_settings
from .images import prepare_cover_image
from .mentions import sync_mentions
from .models import ActionReceipt, Activity, DiplomacyReadReceipt, MoneyEntry, Tournament, TournamentParticipant
from .rules import (
    BUILDING_CAPACITY,
    BUILDINGS,
    DEFENSES,
    FACILITIES,
    GATHER_CAPACITY,
    LAND,
    MAX_MEMBERS,
    OPENING_STOCK,
    QUEUE_SECONDS,
    REACTIONS,
    RECIPES,
    TRADE_ITEMS,
    UNIT_CAPACITY,
    UNITS,
    catalog,
    distance,
    resolve_battle,
)

logger = logging.getLogger(__name__)
EMBLEM_IMAGE_SIZE = 512
MAX_AMOUNT = 1_000_000_000
MAX_TOTAL = 9_007_199_254_740_991
# How many listings one order can fill. A player has at most 50 open listings, and a basket is far smaller.
ORDER_LINES = 50
# The names players see for the two accounts. Goods are kept in a player's own pack or the tribe's shared
# warehouse; TNB is kept in a player's own wallet or the tribe's shared treasury.
PLACES = {'goods': {'personal': 'pack', 'tribe': 'warehouse'}, 'tnb': {'personal': 'wallet', 'tribe': 'treasury'}}


class RequestConflict(APIException):
    status_code = 409
    default_detail = 'This request ID was already used for a different action.'


def new_state():
    return {
        'next_id': 1,
        'tribes': [],
        'players': {},
        'plots': [],
        'jobs': [],
        'units': [],
        'listings': [],
        'messages': [],
        'battle': None,
    }


def _id(state):
    value = state['next_id']
    state['next_id'] += 1
    return value


def _integer(data, key, minimum=1, maximum=MAX_AMOUNT, default=None):
    value = data.get(key, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValidationError(f'{key} must be a whole number from {minimum} to {maximum}.')
    return value


def _text(data, key, maximum, default='', required=False):
    value = data.get(key, default)
    if not isinstance(value, str) or len(value) > maximum or (required and not value.strip()):
        raise ValidationError(f'{key} must be text of at most {maximum} characters.')
    return value.strip()


def _choice(data, key, options, default=None):
    value = data.get(key, default)
    if not isinstance(value, str) or value not in options:
        raise ValidationError(f'Choose a valid {key}.')
    return value


def _find(rows, item_id, label):
    result = next((r for r in rows if r['id'] == item_id), None)
    if result is None:
        raise NotFound(f'{label} not found.')
    return result


def _tribe(state, user_id, required=True):
    tribe = next((t for t in state['tribes'] if any(m['id'] == user_id for m in t['members'])), None)
    if tribe is None and required:
        raise ValidationError('An administrator must assign you to a tribe first.')
    return tribe


def _player(state, user):
    return state['players'].setdefault(
        str(user.pk), {'id': user.pk, 'username': user.username, 'inventory': {}, 'production': {}, 'experience': {}}
    )


def _log(tournament, tribe_id, user_id, text):
    return Activity.objects.create(tournament=tournament, tribe_id=tribe_id, user_id=user_id, text=text)


def _name(item):
    return item.replace('_', ' ')


def _place(account, kind='goods', owner='their'):
    """Activity entries are read by the whole tribe ("their pack"); errors are read by the actor ("your pack")."""
    name = PLACES[kind][account]
    return f'the {name}' if account == 'tribe' else f'{owner} {name}'


def _inventory(state, tribe, user_id, account):
    return tribe['inventory'] if account == 'tribe' else state['players'][str(user_id)]['inventory']


def _items(inventory, item, amount, place=None):
    current = inventory.get(item, 0)
    if current + amount < 0:
        raise ValidationError(f'Not enough {_name(item)}{f" in {place}" if place else ""}.')
    if current + amount > MAX_TOTAL:
        raise ValidationError('Inventory limit reached.')
    inventory[item] = current + amount


def _publish(wallet):
    def publish():
        try:
            wallet.stream()
        except Exception:
            logger.exception('Could not publish Tribes wallet update for wallet %s', wallet.pk)

    transaction.on_commit(publish)


def _wallets(tournament, user_ids):
    if tournament.currency_id is None:
        tournament.currency = Currency.objects.filter(ticker='TNB').first()
    if tournament.currency is None:
        raise ValidationError('TNB is not configured yet.')
    wallets = {}
    for user_id in sorted(set(user_ids)):
        wallets[user_id], _ = Wallet.objects.get_or_create(
            owner_id=user_id, currency=tournament.currency, _for_update=True
        )
    return wallets


def _money(tournament, wallet, amount, reason):
    """Positive amount moves wallet coins into tournament reserve; negative pays out."""
    if amount > 0 and wallet.balance < amount:
        raise ValidationError('Not enough TNB in your wallet.')
    if wallet.balance - amount > MAX_TOTAL:
        raise ValidationError('Wallet balance limit reached.')
    if amount > 0:
        tournament.total_deposited += amount
    else:
        tournament.total_withdrawn -= amount
    if max(tournament.total_deposited, tournament.total_withdrawn) > MAX_TOTAL:
        raise ValidationError('Tournament payment limit reached.')
    wallet.change_balance(-amount, should_stream=False)
    MoneyEntry.objects.create(tournament=tournament, wallet=wallet, amount=amount, reason=reason)
    _publish(wallet)


def _pay(tournament, tribe, user_id, account, amount, wallets, reason):
    if account == 'tribe':
        if tribe['treasury'] < amount:
            raise ValidationError('Not enough TNB in the treasury.')
        tribe['treasury'] -= amount
    else:
        _money(tournament, wallets[user_id], amount, reason)


def _credit(tournament, tribe, user_id, account, amount, wallets, reason):
    if account == 'tribe':
        tribe['treasury'] += amount
    else:
        _money(tournament, wallets[user_id], -amount, reason)


def _conserve(tournament):
    held = sum(t['treasury'] for t in tournament.state['tribes'])
    held += sum(
        listing['quantity'] * listing['price'] for listing in tournament.state['listings'] if listing['kind'] == 'buy'
    )
    held += sum(
        job.get('reserved_tnb', 0)
        for job in tournament.state['jobs']
        if job['kind'] == 'settle' and job['status'] in ('queued', 'working')
    )
    if tournament.total_deposited != tournament.total_withdrawn + tournament.system_revenue + held:
        raise RuntimeError('Tribes TNB conservation check failed.')


def _start(tournament):
    state = tournament.state
    count = len(state['tribes'])
    width = max(1, math.ceil(math.sqrt(count)))
    balance = balance_for(tournament)
    # Every tribe gets the same connected territory inside an equal 5x5 region,
    # with a free border for expansion even at the outer edges of the map.
    homes = [(1 + 5 * x, 1 + 5 * y) for y in range(width) for x in range(width)]
    random.SystemRandom().shuffle(homes)
    resources = list(LAND)
    for y in range(width * 5):
        for x in range(width * 5):
            terrain = resources[(x + 2 * y) % len(resources)]
            state['plots'].append(
                {
                    'id': _id(state),
                    'x': x,
                    'y': y,
                    'terrain': terrain,
                    'tribe_id': None,
                    'price': balance['land_costs']['tnb'],
                    'buildings': [],
                }
            )
    by_position = {(p['x'], p['y']): p for p in state['plots']}
    offsets = [(dx, dy) for dy in range(3) for dx in range(3)]
    for tribe, (x, y) in zip(state['tribes'], homes):
        for terrain, (dx, dy) in zip(balance['starting_territory'], offsets):
            by_position[x + dx, y + dy].update(terrain=terrain, tribe_id=tribe['id'], price=0)
        _log(
            tournament,
            tribe['id'],
            None,
            'The tournament began. Rosters are locked and your shared starting territory is ready.',
        )
    players = sum(len(t['members']) for t in state['tribes'])
    for item, (per_player, price) in OPENING_STOCK.items():
        state['listings'].append(
            {
                'id': _id(state),
                'kind': 'sell',
                'item': item,
                'quantity': per_player * players,
                'price': price,
                'user_id': None,
                'tribe_id': None,
                'account': 'tribe',
            }
        )
    tournament.status = 'active'


def _produce(tournament, until):
    state = tournament.state
    completed = []
    for job in sorted(state['jobs'], key=lambda j: (j['start_at'], j['id'])):
        if job['status'] in ('completed', 'cancelled'):
            continue
        start, end = parse_datetime(job['start_at']), parse_datetime(job['end_at'])
        if until <= start:
            continue
        elapsed = (min(until, end) - start).total_seconds()
        produced = min(job['quantity'], int(elapsed * job['quantity'] / (end - start).total_seconds()))
        delta = produced - job['completed']
        tribe = _find(state['tribes'], job['tribe_id'], 'Tribe')
        if delta:
            if job['kind'] == 'settle':
                plot = _find(state['plots'], job['plot_id'], 'Plot')
                plot['tribe_id'] = tribe['id']
                tournament.system_revenue += job['reserved_tnb']
            elif job['kind'] == 'build':
                plot = _find(state['plots'], job['plot_id'], 'Plot')
                plot['buildings'].append(job['item'])
            elif job['item'] in UNITS or job['item'] in DEFENSES:
                unit = next((u for u in state['units'] if u.get('job_id') == job['id']), None)
                if unit:
                    unit['quantity'] += delta
                else:
                    state['units'].append(
                        {
                            'id': _id(state),
                            'job_id': job['id'],
                            'tribe_id': tribe['id'],
                            'controller_id': job['user_id'],
                            'item': job['item'],
                            'quantity': delta,
                            'plot_id': job['plot_id'],
                            'target_id': job.get('target_id'),
                        }
                    )
            else:
                inventory = _inventory(state, tribe, job['user_id'], job['destination'])
                _items(inventory, job['item'], delta)
            if job['kind'] != 'settle':
                player = state['players'][str(job['user_id'])]
                _items(player['production'], job['item'], delta)
                _items(player['experience'], job['item'], delta)
            job['completed'] = produced
        job['status'] = 'completed' if until >= end else 'working'
        if job['status'] == 'completed':
            _log(
                tournament, tribe['id'], job['user_id'], f'Completed {job["quantity"]} {job["item"].replace("_", " ")}.'
            )
            completed.append(job)
    if completed:
        safely_record(record_completed_work, tournament, completed)


def _finish(tournament):
    state = tournament.state
    # Normally every job is booked before the deadline; remain solvent if a schedule
    # is shortened administratively while settlement is still unfinished.
    for job in state['jobs']:
        if job['kind'] == 'settle' and job['status'] in ('queued', 'working'):
            tribe = _find(state['tribes'], job['tribe_id'], 'Tribe')
            tribe['treasury'] += job['reserved_tnb']
            for item, amount in job['inputs'].items():
                _items(tribe['inventory'], item, amount)
            job['status'] = 'cancelled'
    state['battle'] = resolve_battle(state['tribes'], state['units'], state['plots'])
    refunds = {}
    for listing in state['listings']:
        if listing['kind'] != 'buy' or listing['quantity'] == 0:
            continue
        amount = listing['quantity'] * listing['price']
        if listing['account'] == 'tribe':
            _find(state['tribes'], listing['tribe_id'], 'Tribe')['treasury'] += amount
        else:
            refunds[listing['user_id']] = refunds.get(listing['user_id'], 0) + amount
        listing['quantity'] = 0
    for tribe in state['tribes']:
        members = sorted(m['id'] for m in tribe['members'])
        if members:
            share, remainder = divmod(tribe['treasury'], len(members))
            for index, user_id in enumerate(members):
                amount = share + int(index < remainder)
                if amount:
                    refunds[user_id] = refunds.get(user_id, 0) + amount
            tribe['treasury'] = 0
        _log(
            tournament,
            tribe['id'],
            None,
            'The Great War is complete. Remaining treasury TNB was divided equally among the roster.',
        )
    if refunds:
        wallets = _wallets(tournament, refunds)
        for user_id, amount in sorted(refunds.items()):
            _money(tournament, wallets[user_id], -amount, 'tournament_refund')
    tournament.status = 'finished'


def _advance(tournament, now):
    if tournament.status == 'upcoming' and now >= tournament.starts_at:
        _start(tournament)
    if tournament.status == 'active':
        _produce(tournament, min(now, tournament.ends_at))
        if now >= tournament.ends_at:
            _finish(tournament)
    _conserve(tournament)
    tournament.save()


@transaction.atomic
def advance_tournament(tournament_id):
    """Commit scheduled transitions independently of any subsequent action rejection."""
    tournament = _locked_tournament(tournament_id)
    _advance(tournament, timezone.now())
    return tournament


def sweep_tournaments():
    """A failed game must not prevent unrelated games from starting or finishing."""
    processed, failed = [], []
    for tournament_id in Tournament.objects.exclude(status='finished').order_by('id').values_list('id', flat=True):
        try:
            advance_tournament(tournament_id)
        except Exception:
            logger.exception('Could not advance Tribes tournament %s', tournament_id)
            failed.append(tournament_id)
        else:
            processed.append(tournament_id)
    return {'processed': processed, 'failed': failed}


def tournament_summary(tournament, user=None, request=None):
    user_id = user.pk if user is not None and user.is_authenticated else None
    return {
        'id': tournament.pk,
        'title': tournament.title,
        'cover_image': _media_url(tournament.cover_image.name, request),
        'status': tournament.status,
        'starts_at': tournament.starts_at.isoformat(),
        'ends_at': tournament.ends_at.isoformat(),
        'max_players': tournament.max_players,
        'player_count': tournament.participants.count(),
        'is_participant': bool(user_id and tournament.participants.filter(user_id=user_id).exists()),
    }


def _media_url(name, request=None):
    """Public address of a stored upload, or None when nothing was uploaded."""
    if not name:
        return None
    url = default_storage.url(name)
    return request.build_absolute_uri(url) if request else url


def _avatars(user_ids, request=None):
    """Current avatars by user ID. The tournament only stores IDs and names, so a new avatar shows at once."""
    wanted = {user_id for user_id in user_ids if user_id is not None}
    rows = User.objects.filter(pk__in=wanted).exclude(avatar='').values_list('pk', 'avatar')
    return {user_id: _media_url(name, request) for user_id, name in rows}


def _message_view(message, avatars):
    """A message as its readers get it. Messages sent before edits, deletion, reactions and tags lack the keys."""
    return {
        **message,
        'avatar': avatars.get(message['user_id']),
        'edited_at': message.get('edited_at'),
        'deleted_at': message.get('deleted_at'),
        'reactions': message.get('reactions', []),
        'mentions': message.get('mentions', []),
        'request_id': message.get('request_id'),
    }


def diplomacy_unread(tournament, user_id, tribe_id):
    """Count all incoming letters, independently of the recent-message window."""
    if tribe_id is None:
        return []
    read_positions = dict(
        tournament.diplomacy_reads.filter(user_id=user_id, tribe_id=tribe_id).values_list('from_tribe_id', 'message_id')
    )
    conversations = {}
    for message in tournament.state['messages']:
        sender = message['from_tribe_id']
        if message['to_tribe_id'] != tribe_id or sender == tribe_id or message.get('deleted_at'):
            continue
        conversation = conversations.setdefault(sender, {'tribe_id': sender, 'unread_count': 0, 'latest_message_id': 0})
        conversation['latest_message_id'] = max(conversation['latest_message_id'], message['id'])
        if message['id'] > read_positions.get(sender, 0):
            conversation['unread_count'] += 1
    return sorted(conversations.values(), key=lambda row: row['tribe_id'])


def _serialize(tournament, user, request=None):
    state = copy.deepcopy(tournament.state)
    user_id = user.pk if user is not None and user.is_authenticated else None
    own = _tribe(state, user_id, required=False)
    own_id = own['id'] if own else None
    now = timezone.now()
    market_allowances = allowance_snapshot(tournament, own, now)
    balance = balance_for(tournament)
    for tribe in state['tribes']:
        tribe.pop('market_allowances', None)
        tribe['emblem_image'] = _media_url(tribe.get('emblem_image'), request)
        if tribe['id'] != own_id:
            tribe['treasury'], tribe['inventory'] = None, None
    plots = {p['id']: p for p in state['plots']}
    for plot in plots.values():
        plot['claim_costs'] = {item: amount for item, amount in balance['land_costs'].items() if item != 'tnb'}
        plot['settlement_seconds'] = balance['settlement_seconds']
        if plot['tribe_id'] is None:
            plot['price'] = balance['land_costs']['tnb']
        plot['claim'] = None
    for job in state['jobs']:
        if job['kind'] == 'settle' and job['status'] in ('working', 'queued'):
            plots[job['plot_id']]['claim'] = {
                'job_id': job['id'],
                **{key: job[key] for key in ('tribe_id', 'user_id', 'start_at', 'end_at')},
            }
    for unit in state['units']:
        unit.pop('job_id', None)
        if unit['tribe_id'] != own_id and tournament.status != 'finished':
            unit.pop('target_id', None)
        unit['valid_target_ids'] = []
        if unit['item'] in UNITS:
            unit['valid_target_ids'] = sorted(
                {
                    p['tribe_id']
                    for p in state['plots']
                    if p['tribe_id'] is not None
                    and p['tribe_id'] != unit['tribe_id']
                    and distance(plots[unit['plot_id']], p) <= UNITS[unit['item']]['range']
                }
            )
    jobs = [
        j
        for j in state['jobs']
        if j['tribe_id'] == own_id
        or ((j['item'] in UNITS or j['item'] in DEFENSES) and j['status'] not in ('cancelled', 'completed'))
    ]
    for job in jobs:
        job.pop('inputs', None)
        job.pop('reserved_tnb', None)
        if _placed(job['item']) or job['kind'] == 'settle':
            job['destination'] = None
        if job['tribe_id'] != own_id and tournament.status != 'finished':
            job.pop('target_id', None)
    messages = [m for m in state['messages'] if own_id is not None and own_id in (m['from_tribe_id'], m['to_tribe_id'])]
    messages = messages[-200:]
    activity = []
    if own:
        activity = [
            {
                'id': a.pk,
                'tribe_id': a.tribe_id,
                'user_id': a.user_id,
                'username': a.user.username if a.user else 'Tribes',
                'text': a.text,
                'created_at': a.created_at.isoformat(),
            }
            for a in tournament.activity.filter(tribe_id=own_id, pk__gte=state.get('activity_start_id', 0))
            .select_related('user')
            .order_by('-id')[:200]
        ]
    people = [m for t in state['tribes'] for m in t['members']]
    avatars = _avatars(
        [p['id'] for p in people] + [row['user_id'] for row in (*messages, *activity)] + [user_id], request
    )
    for row in people:
        row['avatar'] = avatars.get(row['id'])
    for row in activity:
        row['avatar'] = avatars.get(row['user_id'])
    messages = [_message_view(message, avatars) for message in messages]
    viewer = None
    if user_id:
        player = state['players'].get(
            str(user_id),
            {'id': user_id, 'username': user.username, 'inventory': {}, 'production': {}, 'experience': {}},
        )
        wallet = Wallet.objects.filter(owner_id=user_id, currency__ticker='TNB').first()
        viewer = {
            **player,
            'avatar': avatars.get(user_id),
            'tribe_id': own_id,
            'is_participant': tournament.participants.filter(user_id=user_id).exists(),
            'wallet_balance': wallet.balance if wallet else 0,
        }
    return {
        'tournament': tournament_summary(tournament, user, request),
        'server_time': now.isoformat(),
        'catalog': catalog(balance),
        'market_allowances': market_allowances,
        'viewer': viewer,
        'tribes': state['tribes'],
        'plots': state['plots'],
        'jobs': sorted(
            [j for j in jobs if j['tribe_id'] == own_id and j['status'] in ('working', 'queued')],
            key=lambda job: (job['user_id'], job['start_at'], job['id']),
        )
        + [j for j in jobs if not (j['tribe_id'] == own_id and j['status'] in ('working', 'queued'))][-500:],
        'units': state['units'],
        'listings': [listing for listing in state['listings'] if listing['quantity'] > 0],
        'messages': messages,
        'diplomacy_unread': diplomacy_unread(tournament, user_id, own_id),
        'activity': activity,
        'activity_start_id': state.get('activity_start_id'),
        'battle': state['battle'],
    }


def get_state(user=None, tournament_id=None, request=None):
    if tournament_id is None:
        raise ValidationError({'tournament_id': 'Select a tournament.'})
    try:
        tournament_id = int(tournament_id)
    except (ValueError, TypeError):
        raise ValidationError({'tournament_id': 'Enter a valid tournament ID.'})
    tournament = advance_tournament(tournament_id)
    return _serialize(tournament, user, request)


def _require_admin(actor, permission='change_tournament'):
    if (
        not actor
        or not actor.is_active
        or not actor.is_staff
        or not (actor.is_superuser or actor.has_perm(f'tribes.{permission}'))
    ):
        raise PermissionDenied('Tournament administration permission is required.')


def _locked_tournament(tournament_id):
    try:
        return Tournament.objects.select_for_update().get(pk=tournament_id)
    except (Tournament.DoesNotExist, ValueError, TypeError):
        raise NotFound('Tournament not found.')


def _editable_tournament(tournament_id, actor):
    _require_admin(actor)
    tournament = _locked_tournament(tournament_id)
    if tournament.status != 'upcoming' or timezone.now() >= tournament.starts_at:
        raise ValidationError('The tournament has started. Its schedule and roster are locked.')
    return tournament


def _configuration(*, title, starts_at, ends_at, max_players):
    title = _text({'title': title}, 'title', 120, required=True)
    max_players = _integer({'max_players': max_players}, 'max_players', maximum=10_000)
    if starts_at is None or timezone.is_naive(starts_at):
        raise ValidationError('Choose a start time with a time zone.')
    if starts_at <= timezone.now():
        raise ValidationError('The tournament must start in the future.')
    ends_at = ends_at or starts_at + timedelta(days=7)
    if timezone.is_naive(ends_at) or ends_at <= starts_at:
        raise ValidationError('The end time must be after the start time.')
    return {'title': title, 'starts_at': starts_at, 'ends_at': ends_at, 'max_players': max_players}


def _balance_configuration(value):
    try:
        validate_balance_settings(value)
    except ModelValidationError as error:
        raise ValidationError({'balance_settings': error.messages}) from error
    return value


@transaction.atomic
def create_tournament(*, title, starts_at, max_players, actor, ends_at=None, cover_image=None, balance_settings=None):
    _require_admin(actor, 'add_tournament')
    values = _configuration(title=title, starts_at=starts_at, ends_at=ends_at, max_players=max_players)
    cover = prepare_cover_image(cover_image) if cover_image else ''
    values['balance_settings'] = _balance_configuration({} if balance_settings is None else balance_settings)
    return Tournament.objects.create(**values, state=new_state(), cover_image=cover)


@transaction.atomic
def update_tournament(
    tournament_id, *, title, starts_at, max_players, actor, ends_at=None, cover_image=None, balance_settings=None
):
    tournament = _editable_tournament(tournament_id, actor)
    values = _configuration(title=title, starts_at=starts_at, ends_at=ends_at, max_players=max_players)
    if tournament.participants.count() > max_players:
        raise ValidationError('Capacity cannot be lower than the enrolled player count.')
    if balance_settings is not None:
        values['balance_settings'] = _balance_configuration(balance_settings)
    old_cover = tournament.cover_image.name
    if cover_image is not None:
        values['cover_image'] = prepare_cover_image(cover_image) if cover_image else ''
    for key, value in values.items():
        setattr(tournament, key, value)
    tournament.save(update_fields=list(values))
    if old_cover and old_cover != tournament.cover_image.name:
        transaction.on_commit(lambda: _delete_cover(old_cover))
    return tournament


def _delete_cover(name):
    try:
        Tournament._meta.get_field('cover_image').storage.delete(name)
    except Exception:
        logger.exception('Could not delete replaced tournament cover %s', name)


def _participant(tournament, user_id):
    try:
        return tournament.participants.select_related('user').get(user_id=user_id).user
    except TournamentParticipant.DoesNotExist:
        raise ValidationError('Add this player to the tournament roster first.')


@transaction.atomic
def add_participant(tournament_id, user_id, *, actor):
    tournament = _editable_tournament(tournament_id, actor)
    if tournament.participants.filter(user_id=user_id).exists():
        return tournament
    if tournament.participants.count() >= tournament.max_players:
        raise ValidationError('This tournament is full.')
    user = User.objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        raise ValidationError('Choose an active user.')
    participant = TournamentParticipant.objects.create(tournament=tournament, user=user)
    _player(tournament.state, user)
    tournament.save(update_fields=['state'])
    safely_record(record_roster_change, tournament, actor, user_id, kind='enrolled', change_id=participant.pk)
    return tournament


def _unassign(tournament, user_id):
    tribe = _tribe(tournament.state, user_id, required=False)
    if tribe is None:
        return
    if tribe['founder_id'] == user_id and len(tribe['members']) > 1:
        raise ValidationError('Choose a replacement captain before moving or removing this captain.')
    tribe['members'] = [member for member in tribe['members'] if member['id'] != user_id]
    if not tribe['members']:
        tournament.state['tribes'].remove(tribe)


@transaction.atomic
def remove_participant(tournament_id, user_id, *, actor):
    tournament = _editable_tournament(tournament_id, actor)
    _participant(tournament, user_id)
    _unassign(tournament, user_id)
    tournament.participants.filter(user_id=user_id).delete()
    tournament.state['players'].pop(str(user_id), None)
    tournament.save(update_fields=['state'])
    return tournament


@transaction.atomic
def create_tribe(tournament_id, *, name, founder_id, actor):
    tournament = _editable_tournament(tournament_id, actor)
    founder = _participant(tournament, founder_id)
    if _tribe(tournament.state, founder_id, required=False):
        raise ValidationError('The captain already belongs to a tribe in this tournament.')
    name = _text({'name': name}, 'name', 40, required=True)
    if any(tribe['name'].casefold() == name.casefold() for tribe in tournament.state['tribes']):
        raise ValidationError('A tribe already uses this name.')
    colors = ['#46634a', '#b65b45', '#467aaa', '#a778b8', '#b28b32', '#398b89', '#a54e7c', '#727780']
    tribe = {
        'id': _id(tournament.state),
        'name': name,
        'emblem': '🛡️',
        'emblem_image': None,
        'color': colors[len(tournament.state['tribes']) % len(colors)],
        'description': '',
        'motto': '',
        'founder_id': founder_id,
        'members': [{'id': founder.pk, 'username': founder.username}],
        'treasury': 0,
        'inventory': {},
    }
    tournament.state['tribes'].append(tribe)
    activity = _log(tournament, tribe['id'], actor.pk, 'Created tribe and assigned its captain.')
    tournament.save(update_fields=['state'])
    safely_record(
        record_roster_change,
        tournament,
        actor,
        founder_id,
        kind='assigned',
        change_id=activity.pk,
        tribe_id=tribe['id'],
    )
    return tournament


@transaction.atomic
def assign_participant(tournament_id, user_id, tribe_id, *, actor):
    tournament = _editable_tournament(tournament_id, actor)
    user = _participant(tournament, user_id)
    target = _find(tournament.state['tribes'], tribe_id, 'Tribe') if tribe_id is not None else None
    current = _tribe(tournament.state, user_id, required=False)
    if target is current:
        return tournament
    if target and len(target['members']) >= MAX_MEMBERS:
        raise ValidationError(f'A tribe can have at most {MAX_MEMBERS} members.')
    _unassign(tournament, user_id)
    if target:
        target['members'].append({'id': user.pk, 'username': user.username})
        activity = _log(tournament, target['id'], actor.pk, f'Assigned {user.username} to the tribe.')
        safely_record(
            record_roster_change,
            tournament,
            actor,
            user_id,
            kind='assigned',
            change_id=activity.pk,
            tribe_id=target['id'],
        )
    tournament.save(update_fields=['state'])
    return tournament


@transaction.atomic
def set_tribe_captain(tournament_id, tribe_id, user_id, *, actor):
    tournament = _editable_tournament(tournament_id, actor)
    tribe = _find(tournament.state['tribes'], tribe_id, 'Tribe')
    if not any(member['id'] == user_id for member in tribe['members']):
        raise ValidationError('The captain must be a member of this tribe.')
    tribe['founder_id'] = user_id
    _log(tournament, tribe_id, actor.pk, 'Changed the tribe captain.')
    tournament.save(update_fields=['state'])
    return tournament


@transaction.atomic
def remove_tribe(tournament_id, tribe_id, *, actor):
    tournament = _editable_tournament(tournament_id, actor)
    tribe = _find(tournament.state['tribes'], tribe_id, 'Tribe')
    tournament.state['tribes'].remove(tribe)
    tournament.save(update_fields=['state'])
    return tournament


def _owned_plot(state, tribe_id, plot_id):
    plot = _find(state['plots'], plot_id, 'Plot')
    if plot['tribe_id'] != tribe_id:
        raise ValidationError('Choose a plot owned by this tribe.')
    return plot


def _placement(state, plot_id, quantity, exclude_unit=None):
    used = sum(u['quantity'] for u in state['units'] if u['plot_id'] == plot_id and u['id'] != exclude_unit)
    used += sum(
        j['quantity'] - j['completed']
        for j in state['jobs']
        if j['plot_id'] == plot_id
        and (j['item'] in UNITS or j['item'] in DEFENSES)
        and j['status'] not in ('cancelled', 'completed')
    )
    used += sum(
        listing['quantity'] for listing in state['listings'] if listing.get('escrow_unit', {}).get('plot_id') == plot_id
    )
    if used + quantity > UNIT_CAPACITY:
        raise ValidationError(
            f'This plot can hold at most {UNIT_CAPACITY} military units and defenses, including queued production.'
        )


def _placed(item):
    """Buildings, soldiers and defenses stand on the plot they were made on. They never enter a pack or warehouse."""
    return item in BUILDINGS or item in UNITS or item in DEFENSES


def _deposit_full(state, plot_id, start, end, user_id):
    """Whether one more player gathering on the plot between start and end would put too many there at once.

    A player's own jobs run one after another, never together, so only other players' jobs are counted.
    """
    events = [(start, 1), (end, -1)]
    for other in state['jobs']:
        if (
            other['kind'] != 'gather'
            or other['plot_id'] != plot_id
            or other['user_id'] == user_id
            or other['status'] in ('cancelled', 'completed')
        ):
            continue
        other_start, other_end = parse_datetime(other['start_at']), parse_datetime(other['end_at'])
        if other_start < end and other_end > start:
            events.extend([(max(start, other_start), 1), (min(end, other_end), -1)])
    # Sweep interval endpoints rather than counting all overlapping bookings.
    occupancy = 0
    for _, change in sorted(events):
        occupancy += change
        if occupancy > GATHER_CAPACITY:
            return True
    return False


def _unstarted(state, user_id):
    """The player's jobs that have not begun, in the order they are due to run."""
    jobs = [j for j in state['jobs'] if j['user_id'] == user_id and j['status'] == 'queued']
    return sorted(jobs, key=lambda j: (parse_datetime(j['start_at']), j['id']))


def _timetable(state, user_id, order, now):
    """New start and end times that run the player's unstarted jobs back to back in the given order.

    Work already under way keeps its times and everything else follows it without a pause. Nothing is changed
    here: a gathering job that would land on a full deposit is refused before any time moves.
    """
    cursor = max(
        [now]
        + [parse_datetime(j['end_at']) for j in state['jobs'] if j['user_id'] == user_id and j['status'] == 'working']
    )
    times = {}
    for job in order:
        start = cursor
        cursor = start + (parse_datetime(job['end_at']) - parse_datetime(job['start_at']))
        if job['kind'] == 'gather' and _deposit_full(state, job['plot_id'], start, cursor, user_id):
            raise ValidationError(
                f'Five players are already gathering {_name(job["item"])} on that plot at the new time. '
                'Try a different order.'
            )
        times[job['id']] = (start, cursor)
    return times


def _retime(order, times, now):
    for job in order:
        start, end = times[job['id']]
        job.update(start_at=start.isoformat(), end_at=end.isoformat(), status='working' if start <= now else 'queued')


def _has_facility(state, tribe_id, item):
    return any(item in plot['buildings'] for plot in state['plots'] if plot['tribe_id'] == tribe_id)


def _single_facility(state, tribe_id, item):
    """A furnace or a workshop serves every member from any plot, so a tribe never gets a second one."""
    if _has_facility(state, tribe_id, item):
        raise ValidationError(f'Your tribe already has a {_name(item)}. One serves every member, from any plot.')
    if any(
        job['tribe_id'] == tribe_id
        and job['kind'] == 'build'
        and job['item'] == item
        and job['status'] not in ('cancelled', 'completed')
        for job in state['jobs']
    ):
        raise ValidationError(f'A {_name(item)} is already being built for your tribe. One serves every member.')


def _queue(tournament, tribe, user, data, now):
    state = tournament.state
    kind = _choice(data, 'kind', ('gather', 'craft', 'build'))
    plot = _owned_plot(state, tribe['id'], _integer(data, 'plot_id'))
    source = _choice(data, 'source', ('personal', 'tribe'), 'tribe')
    destination = _choice(data, 'destination', ('personal', 'tribe'), 'tribe')
    pending = [j for j in state['jobs'] if j['user_id'] == user.pk and j['status'] not in ('cancelled', 'completed')]
    start = max([now] + [parse_datetime(j['end_at']) for j in pending])
    inputs = {}
    if kind == 'gather':
        item = LAND[plot['terrain']]['resource']
        hours = _integer(data, 'hours', 1, 12)
        player = state['players'][str(user.pk)]
        rate = 10 + min(5, player['experience'].get(item, 0) // 100)
        tool = 'axe' if item == 'timber' else ('pickaxe' if item in ('iron_ore', 'coal', 'stone') else None)
        if tool and (player['inventory'].get(tool, 0) or tribe['inventory'].get(tool, 0)):
            rate += 5
        if any(
            b in plot['buildings']
            for b in BUILDINGS
            if item == BUILDINGS[b]['resource']
            or (BUILDINGS[b]['resource'] == 'mining' and item in ('iron_ore', 'coal'))
        ):
            rate += 10
        quantity, seconds = rate * hours, hours * 3600
    else:
        item = _choice(data, 'item', BUILDINGS if kind == 'build' else [r for r in RECIPES if r not in BUILDINGS])
        quantity = 1 if kind == 'build' else _integer(data, 'quantity', 1, 1000)
        recipe = RECIPES[item]
        seconds = recipe['seconds'] * quantity
        if recipe['facility'] and not _has_facility(state, tribe['id'], recipe['facility']):
            raise ValidationError(f'Build a {recipe["facility"]} before manufacturing this item.')
        if kind == 'build':
            if item in FACILITIES:
                _single_facility(state, tribe['id'], item)
            reserved = [
                j
                for j in state['jobs']
                if j['plot_id'] == plot['id'] and j['kind'] == 'build' and j['status'] not in ('cancelled', 'completed')
            ]
            if plot['terrain'] not in BUILDINGS[item]['land']:
                raise ValidationError('That building cannot be constructed on this terrain.')
            if item in plot['buildings'] or any(j['item'] == item for j in reserved):
                raise ValidationError('This building already exists or is queued on this plot.')
            if len(plot['buildings']) + len(reserved) >= BUILDING_CAPACITY:
                raise ValidationError('This plot has reached its building capacity.')
        if item in UNITS or item in DEFENSES:
            _placement(state, plot['id'], quantity)
        inputs = recipe['inputs']
        inventory = _inventory(state, tribe, user.pk, source)
        for ingredient, amount in inputs.items():
            _items(inventory, ingredient, -amount * quantity, _place(source, owner='your'))
    end = start + timedelta(seconds=seconds)
    if end > now + timedelta(seconds=QUEUE_SECONDS):
        raise ValidationError('You can line up at most 24 hours of work.')
    if end > tournament.ends_at:
        raise ValidationError('This work would finish after the final battle.')
    if kind == 'gather' and _deposit_full(state, plot['id'], start, end, user.pk):
        raise ValidationError('Five players are already gathering on this plot during that time.')
    target_id = data.get('target_id')
    if target_id is not None:
        target_id = _integer(data, 'target_id')
        if (
            item not in UNITS
            or target_id == tribe['id']
            or not any(p['tribe_id'] == target_id and distance(plot, p) <= UNITS[item]['range'] for p in state['plots'])
        ):
            raise ValidationError('That tribe is outside the queued unit’s attack range.')
    job = {
        'id': _id(state),
        'user_id': user.pk,
        'tribe_id': tribe['id'],
        'kind': kind,
        'item': item,
        'quantity': quantity,
        'completed': 0,
        'plot_id': plot['id'],
        'start_at': start.isoformat(),
        'end_at': end.isoformat(),
        'status': 'working' if start <= now else 'queued',
        'source': source,
        'destination': None if _placed(item) else destination,
        'inputs': inputs,
        'target_id': target_id,
    }
    state['jobs'].append(job)
    bound = '' if _placed(item) else f' for {_place(destination)}'
    _log(tournament, tribe['id'], user.pk, f'Queued {quantity} {_name(item)} ({kind}){bound}.')


def _settle(tournament, tribe, user, data, now):
    """Reserve one plot and its full cost; ownership is earned by the player's worker finishing the job."""
    state = tournament.state
    plot = _find(state['plots'], _integer(data, 'plot_id'), 'Plot')
    unfinished = [job for job in state['jobs'] if job['status'] in ('queued', 'working')]
    claims = [job for job in unfinished if job['kind'] == 'settle']
    if plot['tribe_id'] is not None:
        raise ValidationError('This land is already owned.')
    if any(job['tribe_id'] == tribe['id'] for job in claims):
        raise ValidationError('Your tribe already has an unfinished settlement. Complete or cancel it first.')
    if any(job['plot_id'] == plot['id'] for job in claims):
        raise ValidationError('Another tribe is already settling this plot.')
    if not any(p['tribe_id'] == tribe['id'] and distance(p, plot) == 1 for p in state['plots']):
        raise ValidationError('New land must be adjacent to your existing territory.')
    balance = balance_for(tournament)
    start = max([now] + [parse_datetime(job['end_at']) for job in unfinished if job['user_id'] == user.pk])
    end = start + timedelta(seconds=balance['settlement_seconds'])
    if end > now + timedelta(seconds=QUEUE_SECONDS):
        raise ValidationError('You can line up at most 24 hours of work.')
    if end > tournament.ends_at:
        raise ValidationError('This settlement would finish after the final battle.')
    costs = balance['land_costs']
    inputs = {item: amount for item, amount in costs.items() if item != 'tnb'}
    for item, amount in inputs.items():
        _items(tribe['inventory'], item, -amount, 'the warehouse')
    _pay(tournament, tribe, user.pk, 'tribe', costs['tnb'], {}, 'settlement_reserve')
    state['jobs'].append(
        {
            'id': _id(state),
            'user_id': user.pk,
            'tribe_id': tribe['id'],
            'kind': 'settle',
            'item': 'land',
            'quantity': 1,
            'completed': 0,
            'plot_id': plot['id'],
            'start_at': start.isoformat(),
            'end_at': end.isoformat(),
            'status': 'working' if start <= now else 'queued',
            'source': 'tribe',
            'destination': None,
            'inputs': inputs,
            'reserved_tnb': costs['tnb'],
            'target_id': None,
        }
    )
    _log(
        tournament,
        tribe['id'],
        user.pk,
        f'Queued settlement at ({plot["x"]}, {plot["y"]}); resources and {costs["tnb"]} TNB reserved. '
        'The plot becomes shared territory when settlement finishes.',
    )


def _cancel_job(tournament, tribe, user, data, now):
    job = _find(tournament.state['jobs'], _integer(data, 'job_id'), 'Job')
    if job['user_id'] != user.pk:
        raise PermissionDenied('Only the player who queued this work can cancel it.')
    if job['status'] in ('completed', 'cancelled'):
        raise ValidationError('That work is no longer in the queue.')
    inventory = _inventory(tournament.state, tribe, user.pk, job['source'])
    for item, amount in job['inputs'].items():
        _items(inventory, item, amount * (job['quantity'] - job['completed']))
    if job['kind'] == 'settle':
        tribe['treasury'] += job['reserved_tnb']
    job['status'] = 'cancelled'
    # The work behind it moves up so the player is not left idle. When that would put a gathering job on a
    # deposit that is full at the earlier time, the rest of the queue keeps the times it had.
    queue = _unstarted(tournament.state, user.pk)
    try:
        _retime(queue, _timetable(tournament.state, user.pk, queue, now), now)
    except ValidationError:
        pass
    returned = f' and unused materials went back to {_place(job["source"])}' if job['inputs'] else ''
    # Teammates read this, so it names what was dropped: the part of the job that had not been made yet
    remaining = job['quantity'] - job['completed']
    _log(
        tournament,
        tribe['id'],
        user.pk,
        f'Cancelled {remaining} {_name(job["item"])} ({job["kind"]}); finished work was kept{returned}.',
    )


def _waiting_job(state, user, job_id):
    job = _find(state['jobs'], job_id, 'Job')
    if job['user_id'] != user.pk:
        raise PermissionDenied('Only the player who queued this work can reorder it.')
    if job['status'] != 'queued':
        raise ValidationError('Only work that has not started can be moved.')
    return job


def _move_job(tournament, user, data, now):
    """Put one unstarted job in front of another, or last, and run the player's queue back to back in that order."""
    state = tournament.state
    job = _waiting_job(state, user, _integer(data, 'job_id'))
    before = None
    if data.get('before_job_id') is not None:
        before = _waiting_job(state, user, _integer(data, 'before_job_id'))
        if before is job:
            raise ValidationError('Choose a different job to move this one in front of.')
    queue = [j for j in _unstarted(state, user.pk) if j is not job]
    queue.insert(queue.index(before) if before else len(queue), job)
    _retime(queue, _timetable(state, user.pk, queue, now), now)


def _restore_units(state, listing, tribe_id, controller_id, plot_id, quantity):
    _owned_plot(state, tribe_id, plot_id)
    _placement(state, plot_id, quantity)
    state['units'].append(
        {
            'id': _id(state),
            'tribe_id': tribe_id,
            'controller_id': controller_id,
            'item': listing['item'],
            'quantity': quantity,
            'plot_id': plot_id,
            'target_id': None,
        }
    )


def _trade(tournament, tribe, user, action, data):
    state = tournament.state
    if action == 'create_listing':
        kind = _choice(data, 'kind', ('sell', 'buy'))
        item = _choice(data, 'item', [*TRADE_ITEMS, *UNITS, *DEFENSES])
        quantity = _integer(data, 'quantity', 1, 1_000_000)
        price = _integer(data, 'price', 1, 1_000_000)
        account = _choice(data, 'account', ('personal', 'tribe'), 'personal')
        if (
            len([listing for listing in state['listings'] if listing['user_id'] == user.pk and listing['quantity'] > 0])
            >= 50
        ):
            raise ValidationError('You can have at most 50 open listings.')
        escrow_unit = None
        if item in UNITS or item in DEFENSES:
            if kind != 'sell':
                raise ValidationError('Military units can be sold directly; buy orders are for materials and tools.')
            unit = _find(state['units'], _integer(data, 'unit_id'), 'Unit')
            if unit['controller_id'] != user.pk or unit['tribe_id'] != tribe['id']:
                raise PermissionDenied('Only the controller may sell these units.')
            if unit['item'] != item or unit['quantity'] < quantity:
                raise ValidationError('Choose a matching unit batch with enough units.')
            escrow_unit = {'controller_id': user.pk, 'plot_id': unit['plot_id']}
            unit['quantity'] -= quantity
            unit.pop('job_id', None)
            if unit['quantity'] == 0:
                state['units'].remove(unit)
        elif kind == 'sell':
            _items(_inventory(state, tribe, user.pk, account), item, -quantity, _place(account, owner='your'))
        else:
            wallets = _wallets(tournament, [user.pk]) if account == 'personal' else {}
            _pay(tournament, tribe, user.pk, account, quantity * price, wallets, 'buy_order_escrow')
        listing = {
            'id': _id(state),
            'kind': kind,
            'item': item,
            'quantity': quantity,
            'price': price,
            'user_id': user.pk,
            'tribe_id': tribe['id'],
            'account': account,
        }
        if escrow_unit:
            listing['escrow_unit'] = escrow_unit
        state['listings'].append(listing)
        if kind == 'buy':
            terms = f'paid from {_place(account, "tnb")}'
        elif escrow_unit:
            terms = f'paid into {_place(account, "tnb")}'
        else:
            terms = f'from {_place(account)}'
        _log(
            tournament,
            tribe['id'],
            user.pk,
            f'Listed {kind} order #{listing["id"]}: {quantity} {_name(item)} at {price} TNB each, {terms}.',
        )
        return
    listing = _find(state['listings'], _integer(data, 'listing_id'), 'Listing')
    if listing['quantity'] == 0:
        raise ValidationError('This listing is already closed.')
    owner_tribe = _find(state['tribes'], listing['tribe_id'], 'Tribe') if listing['user_id'] else None
    if action == 'cancel_listing':
        if listing['user_id'] != user.pk:
            raise PermissionDenied('Only the creator can cancel this listing.')
        quantity = listing['quantity']
        listing['quantity'] = 0
        if listing.get('escrow_unit'):
            _restore_units(state, listing, tribe['id'], user.pk, listing['escrow_unit']['plot_id'], quantity)
        elif listing['kind'] == 'sell':
            _items(_inventory(state, owner_tribe, user.pk, listing['account']), listing['item'], quantity)
        else:
            wallets = _wallets(tournament, [user.pk]) if listing['account'] == 'personal' else {}
            _credit(
                tournament,
                owner_tribe,
                user.pk,
                listing['account'],
                quantity * listing['price'],
                wallets,
                'buy_order_refund',
            )
        if listing.get('escrow_unit'):
            returned = 'units returned to their plot'
        elif listing['kind'] == 'sell':
            returned = f'goods returned to {_place(listing["account"])}'
        else:
            returned = f'TNB returned to {_place(listing["account"], "tnb")}'
        _log(
            tournament,
            tribe['id'],
            user.pk,
            f'Cancelled order #{listing["id"]}: {quantity} {_name(listing["item"])} at {listing["price"]} TNB each; {returned}.',
        )
        return
    _fillable(listing, tribe, user)
    quantity = _integer(data, 'quantity', 1, listing['quantity'])
    account = _choice(data, 'account', ('personal', 'tribe'), 'personal')
    _fill(
        tournament, tribe, user, listing, quantity, account, data, _fill_wallets(tournament, user, account, [listing])
    )


def _fillable(listing, tribe, user):
    if listing['user_id'] == user.pk or (listing['account'] == 'tribe' and listing['tribe_id'] == tribe['id']):
        raise ValidationError(
            'You cannot fill your own listing, or one placed from your tribe’s warehouse or treasury.'
        )


def _fill_wallets(tournament, user, account, listings):
    """Every wallet an order touches, locked once and in one order however many listings it fills."""
    ids = [user.pk] if account == 'personal' else []
    ids += [listing['user_id'] for listing in listings if listing['user_id'] and listing['account'] == 'personal']
    return _wallets(tournament, ids) if ids else {}


def _fill(tournament, tribe, user, listing, quantity, account, data, wallets):
    state = tournament.state
    owner_tribe = _find(state['tribes'], listing['tribe_id'], 'Tribe') if listing['user_id'] else None
    buyer = tribe if listing['kind'] == 'sell' else owner_tribe
    consume_allowance(tournament, buyer, listing['item'], quantity, timezone.now())
    amount = quantity * listing['price']
    owner_account = listing['account']
    listing['quantity'] -= quantity
    if listing['kind'] == 'sell':
        _pay(tournament, tribe, user.pk, account, amount, wallets, 'market_purchase')
        if listing.get('escrow_unit'):
            _restore_units(state, listing, tribe['id'], user.pk, _integer(data, 'plot_id'), quantity)
        else:
            _items(_inventory(state, tribe, user.pk, account), listing['item'], quantity)
        if listing['user_id'] is None:
            tournament.system_revenue += amount
        else:
            _credit(tournament, owner_tribe, listing['user_id'], owner_account, amount, wallets, 'market_sale')
    else:
        _items(_inventory(state, tribe, user.pk, account), listing['item'], -quantity, _place(account, owner='your'))
        _items(_inventory(state, owner_tribe, listing['user_id'], owner_account), listing['item'], quantity)
        _credit(tournament, tribe, user.pk, account, amount, wallets, 'buy_order_filled')
    counterparty = owner_tribe['name'] if owner_tribe else 'the opening market'
    name = _name(listing['item'])
    # Whoever fills a sell order pays; whoever fills a buy order is paid. The order's owner is on the other side.
    selling = listing['kind'] == 'sell'
    _log(
        tournament,
        tribe['id'],
        user.pk,
        f'Filled order #{listing["id"]} with {counterparty}: {quantity} {name} at {listing["price"]} TNB each '
        f'({amount} TNB {"paid from" if selling else "paid into"} {_place(account, "tnb")}).',
    )
    if owner_tribe:
        _log(
            tournament,
            owner_tribe['id'],
            user.pk,
            f'Order #{listing["id"]} filled by {tribe["name"]}: {quantity} {name} for {amount} TNB '
            f'({"paid into" if selling else "paid from"} {_place(owner_account, "tnb", "the owner’s")}).',
        )


def _fill_listings(tournament, tribe, user, data):
    """Fill several listings as one order: one account for all of it, and either every line goes through or none.

    A player shopping for five raw materials used to send five commands and pick the account five times. Here the
    whole basket is one command, so a listing that sold out in the meantime rejects the order with nothing changed
    and the player sees which line to correct. Each line is recorded exactly as a single fill is.
    """
    state = tournament.state
    account = _choice(data, 'account', ('personal', 'tribe'), 'personal')
    orders = data.get('orders')
    if (
        not isinstance(orders, list)
        or not 1 <= len(orders) <= ORDER_LINES
        or not all(isinstance(order, dict) for order in orders)
    ):
        raise ValidationError(f'orders must list from 1 to {ORDER_LINES} listings.')
    lines = []
    for order in orders:
        listing = _find(state['listings'], _integer(order, 'listing_id'), 'Listing')
        if any(listing is other for other, _, _ in lines):
            raise ValidationError('Each listing can appear only once in an order.')
        offer = f'{_name(listing["item"])} at {listing["price"]} TNB each'
        if listing['quantity'] == 0:
            raise ValidationError(f'The listing for {offer} has closed. Nothing was traded.')
        _fillable(listing, tribe, user)
        quantity = _integer(order, 'quantity')
        if quantity > listing['quantity']:
            raise ValidationError(f'Only {listing["quantity"]} left of {offer}. Nothing was traded.')
        lines.append((listing, quantity, order))
    wallets = _fill_wallets(tournament, user, account, [listing for listing, _, _ in lines])
    for listing, quantity, order in lines:
        _fill(tournament, tribe, user, listing, quantity, account, order, wallets)


def _active_action(tournament, tribe, user, action, data, now):
    state = tournament.state
    if action in ('treasury_deposit', 'treasury_withdraw'):
        amount = _integer(data, 'amount')
        wallet = _wallets(tournament, [user.pk])[user.pk]
        if action == 'treasury_deposit':
            _money(tournament, wallet, amount, action)
            tribe['treasury'] += amount
        else:
            if tribe['treasury'] < amount:
                raise ValidationError('Not enough TNB in the treasury.')
            tribe['treasury'] -= amount
            _money(tournament, wallet, -amount, action)
        if action == 'treasury_deposit':
            _log(tournament, tribe['id'], user.pk, f'Deposited {amount} TNB from their wallet into the treasury.')
        else:
            _log(tournament, tribe['id'], user.pk, f'Withdrew {amount} TNB from the treasury into their wallet.')
    elif action == 'purchase_land':
        _settle(tournament, tribe, user, data, now)
    elif action == 'queue':
        _queue(tournament, tribe, user, data, now)
    elif action == 'cancel_job':
        _cancel_job(tournament, tribe, user, data, now)
    elif action == 'move_job':
        _move_job(tournament, user, data, now)
    elif action in ('create_listing', 'fill_listing', 'cancel_listing'):
        _trade(tournament, tribe, user, action, data)
    elif action == 'fill_listings':
        _fill_listings(tournament, tribe, user, data)
    elif action == 'transfer_items':
        item = _choice(data, 'item', TRADE_ITEMS)
        quantity = _integer(data, 'quantity', 1, 1_000_000)
        source = _choice(data, 'source', ('personal', 'tribe'), 'personal')
        destination = _choice(data, 'destination', ('personal', 'tribe'), 'tribe')
        recipient_id = _integer(data, 'recipient_user_id', default=user.pk)
        recipient_tribe_id = _integer(data, 'recipient_tribe_id', default=tribe['id'])
        recipient_tribe = _find(state['tribes'], recipient_tribe_id, 'Tribe')
        if destination == 'personal' and (
            recipient_tribe_id != tribe['id'] or not any(m['id'] == recipient_id for m in tribe['members'])
        ):
            raise ValidationError('Goods can go into a pack only when it is yours or a teammate’s.')
        _items(_inventory(state, tribe, user.pk, source), item, -quantity, _place(source, owner='your'))
        _items(_inventory(state, recipient_tribe, recipient_id, destination), item, quantity)
        goods = f'{quantity} {_name(item)} from {_place(source)}'
        if recipient_tribe_id != tribe['id']:
            _log(tournament, tribe['id'], user.pk, f'Sent {goods} to {recipient_tribe["name"]}.')
            _log(
                tournament,
                recipient_tribe_id,
                user.pk,
                f'Sent {quantity} {_name(item)} from {tribe["name"]} into the warehouse.',
            )
        elif destination == 'tribe':
            _log(tournament, tribe['id'], user.pk, f'Stored {goods} in the warehouse.')
        elif recipient_id == user.pk:
            _log(tournament, tribe['id'], user.pk, f'Took {goods} into their pack.')
        else:
            recipient = next(member for member in tribe['members'] if member['id'] == recipient_id)
            _log(tournament, tribe['id'], user.pk, f'Gave {goods} to {recipient["username"]}.')
    elif action in ('deploy', 'transfer_unit'):
        unit = _find(state['units'], _integer(data, 'unit_id'), 'Unit')
        if unit['controller_id'] != user.pk or unit['tribe_id'] != tribe['id']:
            raise PermissionDenied('Only the current controller can change this unit.')
        target_tribe = tribe
        if action == 'transfer_unit':
            recipient_id = _integer(data, 'recipient_user_id')
            target_tribe = _tribe(state, recipient_id)
        plot = _owned_plot(state, target_tribe['id'], _integer(data, 'plot_id'))
        _placement(state, plot['id'], unit['quantity'], unit['id'])
        if action == 'transfer_unit':
            unit.update(controller_id=recipient_id, tribe_id=target_tribe['id'], target_id=None, plot_id=plot['id'])
            # Detach a produced batch from its job: future completed units stay with the player who made them.
            unit.pop('job_id', None)
            # Another tribe's record gets its own line. Between teammates the sender's line below says it all.
            if target_tribe['id'] != tribe['id']:
                receiver = next(member for member in target_tribe['members'] if member['id'] == recipient_id)
                _log(
                    tournament,
                    target_tribe['id'],
                    user.pk,
                    f'Handed {unit["quantity"]} {_name(unit["item"])} to {receiver["username"]}, '
                    'who now chooses its target.',
                )
        else:
            target = data.get('target_id')
            if target is not None:
                target = _integer(data, 'target_id')
                if (
                    unit['item'] not in UNITS
                    or target == tribe['id']
                    or not any(
                        p['tribe_id'] == target and distance(plot, p) <= UNITS[unit['item']]['range']
                        for p in state['plots']
                    )
                ):
                    raise ValidationError('That tribe is outside this unit’s attack range.')
            unit.update(plot_id=plot['id'], target_id=target)
            unit.pop('job_id', None)
        if action == 'transfer_unit':
            recipient = next(member for member in target_tribe['members'] if member['id'] == recipient_id)
            _log(
                tournament,
                tribe['id'],
                user.pk,
                f'Transferred {unit["quantity"]} {unit["item"]} to {recipient["username"]} of {target_tribe["name"]} at ({plot["x"]}, {plot["y"]}); targets cleared.',
            )
        else:
            target_name = _find(state['tribes'], target, 'Tribe')['name'] if target is not None else 'unassigned'
            _log(
                tournament,
                tribe['id'],
                user.pk,
                f'Deployed {unit["quantity"]} {unit["item"]} at ({plot["x"]}, {plot["y"]}); target: {target_name}.',
            )
    else:
        raise ValidationError('Unknown game action.')


def _founded_tribe(tournament, user):
    if tournament.status == 'finished' or timezone.now() >= tournament.ends_at:
        raise ValidationError('This tournament has ended; all actions are locked.')
    tribe = _tribe(tournament.state, user.pk, required=False)
    if not tribe or tribe['founder_id'] != user.pk:
        raise PermissionDenied('Only the founder can change the tribe emblem.')
    return tribe


def set_emblem(user, tournament_id, image, request=None):
    """Make a square picture the emblem of the tribe the user founded, in any tournament that is still open."""
    is_valid, error = validate_image_dimensions(image, EMBLEM_IMAGE_SIZE, EMBLEM_IMAGE_SIZE)
    if not is_valid:
        raise ValidationError({'image': [error]})
    # Reading the dimensions leaves the file position at the end
    image.seek(0)
    advance_tournament(tournament_id)
    try:
        _founded_tribe(Tournament.objects.get(pk=tournament_id), user)
    except Tournament.DoesNotExist:
        raise NotFound('Tournament not found.')
    # Only a founder gets this far, and the file is stored before the tournament lock is taken so that a slow
    # upload never holds up other players. The founder is checked again once the tournament is locked.
    file = process_image(image)
    name = default_storage.save(f'images/{file.name}', file)
    with transaction.atomic():
        tournament = Tournament.objects.select_for_update().get(pk=tournament_id)
        tribe = _founded_tribe(tournament, user)
        tribe['emblem_image'] = name
        _log(tournament, tribe['id'], user.pk, 'Changed the tribe emblem.')
        tournament.save(update_fields=['state'])
        return _serialize(tournament, user, request)


def perform_action(user, data, request=None):
    try:
        return _perform_action(user, data, request)
    except APIException as exc:
        # Record only after the rejected command's transaction/savepoint has
        # rolled back. Scheduled production may still have committed separately.
        safely_record(record_rejection, user, data, exc)
        raise


def _perform_action(user, data, request=None):
    if not isinstance(data, dict):
        raise ValidationError('Expected an action object.')
    tournament_id = _integer(data, 'tournament_id')
    advance_tournament(tournament_id)
    try:
        request_id = UUID(str(data.get('request_id')))
    except (ValueError, TypeError, AttributeError):
        raise ValidationError('A valid request_id UUID is required.')
    action = _text(data, 'action', 40, required=True)
    fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    rejection = None
    with transaction.atomic():
        tournament = _locked_tournament(tournament_id)
        now = timezone.now()
        _advance(tournament, now)
        receipt = ActionReceipt.objects.filter(tournament=tournament, actor=user, request_id=request_id).first()
        if receipt:
            if receipt.fingerprint != fingerprint:
                rejection = RequestConflict()
            else:
                return _serialize(tournament, user, request)
        else:
            # Savepoint rolls back a rejected command, while the outer transaction
            # commits start/finish if a deadline passed while waiting for the lock.
            try:
                with transaction.atomic():
                    if tournament.status == 'finished':
                        raise ValidationError('This tournament has ended; all actions are locked.')
                    if not tournament.participants.filter(user=user).exists():
                        raise PermissionDenied('You are not enrolled in this tournament.')
                    tribe = _tribe(tournament.state, user.pk)
                    _execute_action(tournament, tribe, user, action, data, now, request)
                    _conserve(tournament)
                    tournament.save()
                    receipt = ActionReceipt.objects.create(
                        tournament=tournament, actor=user, request_id=request_id, fingerprint=fingerprint, action=action
                    )
                    safely_record(record_action, tournament, receipt)
            except APIException as exc:
                rejection = exc
        if rejection is None:
            result = _serialize(tournament, user, request)
    if rejection is not None:
        raise rejection
    return result


def _tag(tournament, message, user, request):
    """Record who a message tags and bring the notifications of those people in line with it."""
    sender, recipient = (
        next((t for t in tournament.state['tribes'] if t['id'] == message[key]), None)
        for key in ('from_tribe_id', 'to_tribe_id')
    )
    sync_mentions(tournament, message, user, sender, recipient, avatar=_media_url(user.avatar.name, request))


def _change_message(tournament, tribe, user, action, data, now, request=None):
    """Edit or delete one's own message, or react to any message of a conversation the tribe is part of.

    Tribe chat and letters to another tribe follow the same rules. An author may reword or take back anything
    they wrote until the tournament ends, a promise to another tribe included: going back on one's word is part
    of the diplomacy. It cannot be done unseen, though. An edit is stamped with its time, and a deleted message
    leaves an empty entry behind in place of its words. The notifications of the people a message tags follow it.
    """
    message_id = _integer(data, 'message_id')
    message = next((m for m in tournament.state['messages'] if m['id'] == message_id), None)
    # A message of a conversation the tribe is not part of is reported as missing, so its existence stays private
    if message is None or tribe['id'] not in (message['from_tribe_id'], message['to_tribe_id']):
        raise NotFound('Message not found.')
    if message.get('deleted_at'):
        raise ValidationError('This message was deleted.')
    if action == 'react_message':
        emoji = _choice(data, 'emoji', REACTIONS)
        reactions = message.setdefault('reactions', [])
        reaction = next((r for r in reactions if r['emoji'] == emoji), None)
        if reaction is None:
            reactions.append({'emoji': emoji, 'user_ids': [user.pk]})
        elif user.pk not in reaction['user_ids']:
            reaction['user_ids'].append(user.pk)
        else:
            # Choosing the same emoji again takes the reaction back
            reaction['user_ids'].remove(user.pk)
            if not reaction['user_ids']:
                reactions.remove(reaction)
        return
    if message['user_id'] != user.pk:
        raise PermissionDenied('Only the author can change a message.')
    target = next((t for t in tournament.state['tribes'] if t['id'] == message['to_tribe_id']), None)
    target_name = target['name'] if target else 'a tribe that has left'
    if action == 'edit_message':
        text = _text(data, 'text', 2000, required=True)
        if text == message['text']:
            return
        message.update(text=text, edited_at=now.isoformat())
        _log(tournament, tribe['id'], user.pk, f'Edited a message to {target_name}.')
    else:
        message.update(text='', edited_at=None, deleted_at=now.isoformat(), reactions=[])
        _log(tournament, tribe['id'], user.pk, f'Deleted a message to {target_name}.')
    _tag(tournament, message, user, request)


def _execute_action(tournament, tribe, user, action, data, now, request=None):
    if action == 'message':
        target = _find(tournament.state['tribes'], _integer(data, 'to_tribe_id', default=tribe['id']), 'Tribe')
        text = _text(data, 'text', 2000, required=True)
        last = [m for m in tournament.state['messages'] if m['user_id'] == user.pk and m['to_tribe_id'] == target['id']]
        if last and (now - parse_datetime(last[-1]['created_at'])).total_seconds() < 2:
            raise ValidationError('Please wait a moment before sending another message.')
        message = {
            'id': _id(tournament.state),
            'from_tribe_id': tribe['id'],
            'to_tribe_id': target['id'],
            'user_id': user.pk,
            'username': user.username,
            'text': text,
            'created_at': now.isoformat(),
            'request_id': str(data['request_id']),
        }
        tournament.state['messages'].append(message)
        _tag(tournament, message, user, request)
        _log(tournament, tribe['id'], user.pk, f'Sent a message to {target["name"]}.')
    elif action in ('edit_message', 'delete_message', 'react_message'):
        _change_message(tournament, tribe, user, action, data, now, request)
    else:
        if tournament.status != 'active':
            raise ValidationError('Production, trading and treasury TNB open when the tournament starts.')
        _active_action(tournament, tribe, user, action, data, now)


def activity_page(user, tournament_id, before=None, request=None):
    try:
        tournament = Tournament.objects.get(pk=tournament_id)
    except Tournament.DoesNotExist:
        raise NotFound('Tournament not found.')
    tribe = _tribe(tournament.state, user.pk, required=False)
    if tribe is None:
        raise PermissionDenied('Activity is private to this tournament’s tribe members.')
    query = (
        tournament.activity.filter(tribe_id=tribe['id'], pk__gte=tournament.state.get('activity_start_id', 0))
        .select_related('user')
        .order_by('-id')
    )
    if before is not None:
        query = query.filter(pk__lt=before)
    rows = list(query[:101])
    results = [
        {
            'id': row.pk,
            'tribe_id': row.tribe_id,
            'user_id': row.user_id,
            'username': row.user.username if row.user else 'Tribes',
            'avatar': _media_url(row.user.avatar.name, request) if row.user else None,
            'text': row.text,
            'created_at': row.created_at.isoformat(),
        }
        for row in rows[:100]
    ]
    return {'results': results, 'next_before': results[-1]['id'] if len(rows) > 100 else None}


def messages_page(user, tournament_id, before=None, request=None, tribe_id=None):
    try:
        tournament = Tournament.objects.get(pk=tournament_id)
    except Tournament.DoesNotExist:
        raise NotFound('Tournament not found.')
    tribe = _tribe(tournament.state, user.pk, required=False)
    if tribe is None:
        raise PermissionDenied('Correspondence is private to this tournament’s tribe members.')
    rows = sorted(
        (
            message
            for message in tournament.state['messages']
            if tribe['id'] in (message['from_tribe_id'], message['to_tribe_id'])
            and (before is None or message['id'] < before)
            and (tribe_id is None or {message['from_tribe_id'], message['to_tribe_id']} == {tribe['id'], tribe_id})
        ),
        key=lambda message: message['id'],
        reverse=True,
    )
    avatars = _avatars([row['user_id'] for row in rows[:100]], request)
    results = [_message_view(row, avatars) for row in rows[:100]]
    return {'results': results, 'next_before': results[-1]['id'] if len(rows) > 100 else None}


@transaction.atomic
def mark_messages_read(user, tournament_id, tribe_id, message_id):
    # Share the send/roster lock so membership, the acknowledged message and the
    # returned count belong to one snapshot. No gameplay advance or full state save.
    tournament = _locked_tournament(tournament_id)
    own = _tribe(tournament.state, user.pk, required=False)
    if own is None:
        raise PermissionDenied('Correspondence is private to this tournament’s tribe members.')
    message = next(
        (
            row
            for row in tournament.state['messages']
            if row['id'] == message_id
            and row['from_tribe_id'] == tribe_id
            and row['to_tribe_id'] == own['id']
            and tribe_id != own['id']
        ),
        None,
    )
    if message is None:
        raise NotFound('Message not found.')
    receipt, created = DiplomacyReadReceipt.objects.get_or_create(
        tournament=tournament,
        user=user,
        tribe_id=own['id'],
        from_tribe_id=tribe_id,
        defaults={'message_id': message_id},
    )
    if not created and receipt.message_id < message_id:
        receipt.message_id = message_id
        receipt.save(update_fields=['message_id'])
    return {'diplomacy_unread': diplomacy_unread(tournament, user.pk, own['id'])}
