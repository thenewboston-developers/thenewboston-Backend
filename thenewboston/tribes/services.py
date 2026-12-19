"""Authoritative country tournaments. Tournament -> fund -> sorted wallet lock order.

All actions catch up production before inventory or membership can change. Tile
arrays are deterministic; only changed supplies and placements are persisted.
"""

import copy
import hashlib
import json
import logging
import math
import secrets
from collections import Counter
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID

from django.core.exceptions import ValidationError as ModelValidationError
from django.core.files.storage import default_storage
from django.db import connection, transaction
from django.db.models import Count, Sum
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

from . import awards, career, combat, contracts, research, unread, uranium, wording, world
from .balance import balance_for, validate_balance_settings
from .countries import COUNTRIES, world_plots
from .images import prepare_cover_image, prepare_message_image
from .membership import asset_members
from .mentions import sync_mentions
from .models import (
    ActionReceipt,
    Activity,
    DiplomacyReadReceipt,
    MarketTrade,
    MessageImage,
    MoneyEntry,
    PlotState,
    Tournament,
    TournamentParticipant,
)
from .notices import Watch
from .rules import (
    BUILDINGS,
    BULK_LIMIT,
    CAPITAL,
    CAPITAL_HEALTH,
    CRAFTED,
    DEFENSES,
    FACILITIES,
    FOOD,
    FOOD_PER_MEMBER_DAY,
    LEGACY_RECIPES,
    MAX_BUILDING_LEVEL,
    MAX_MESSAGE_IMAGES,
    MAX_PACK_LEVEL,
    MAX_PINNED_MESSAGES,
    MEALS,
    NATURAL_GROUND,
    OPENING_STOCK,
    PLACED,
    QUEUE_SECONDS,
    REACTIONS,
    RECIPES,
    RESOURCES,
    STANDING_ORDERS,
    STARTING_FOOD_DAYS,
    STORE_ROOM,
    TILE_SIZE,
    TILE_YIELD,
    TOWN,
    TRADE_ITEMS,
    UNITS,
    UNLEVELLED,
    WORK_REACH,
    catalog,
    distance,
    pack_capacity,
    pack_upgrade_cost,
    store_capacity,
    store_for,
    work_area,
    work_seconds,
)

logger = logging.getLogger(__name__)
MAX_AMOUNT = 1_000_000_000
MAX_TOTAL = 9_007_199_254_740_991
EMBLEM_IMAGE_SIZE = 512
# A message that is rejected or never sent leaves its uploads behind. One player can have this many of them at a
# time; they are removed once they are this old.
MAX_UNSENT_MESSAGE_IMAGES = MAX_MESSAGE_IMAGES * 3
UNSENT_MESSAGE_IMAGE_LIFETIME = timedelta(hours=24)
NO_ROOM = 'The receiving pack, warehouse or food store has no room for these goods.'
# How many of a country's jobs its citizens are sent, beside all that are unfinished
RECENT_JOBS = 500
# What a job keeps to itself. Players are shown the rest of it.
PRIVATE_JOB_KEYS = ('reserved', 'reserved_tnb', 'fraction')


class RequestConflict(APIException):
    status_code = 409
    default_detail = 'This request ID was already used for a different action.'


def _id(state):
    value = state['next_id']
    state['next_id'] += 1
    return value


def _integer(data, key, minimum=1, maximum=MAX_AMOUNT, default=None):
    value = data.get(key, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValidationError(f'{key} must be a whole number from {minimum} to {maximum}.')
    return value


def _integers(data, key, maximum):
    """A list of different IDs, in the order they are given."""
    values = data.get(key)
    if (
        not isinstance(values, list)
        or not 1 <= len(values) <= maximum
        or any(type(value) is not int or not 1 <= value <= MAX_AMOUNT for value in values)
        or len(set(values)) != len(values)
    ):
        raise ValidationError(f'{key} must list from 1 to {maximum} different IDs.')
    return values


def _rows(data, key, maximum):
    rows = data.get(key)
    if not isinstance(rows, list) or not 1 <= len(rows) <= maximum or not all(isinstance(r, dict) for r in rows):
        raise ValidationError(f'{key} must list from 1 to {maximum} places.')
    return rows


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
    tribe = next((t for t in state.get('tribes', []) if any(m['id'] == user_id for m in t['members'])), None)
    if tribe is None and required:
        raise ValidationError('Join a country before starting work or trades.')
    return tribe


def _player(state, user):
    return state['players'].setdefault(
        str(user.pk), {'id': user.pk, 'username': user.username, 'inventory': {}, 'production': {}}
    )


def _log(tournament, tribe_id, user_id, text, topic='tribe'):
    """Write one entry of a country's record. `wording` says how its text is put."""
    return Activity.objects.create(tournament=tournament, tribe_id=tribe_id, user_id=user_id, text=text, topic=topic)


def _plot(tournament, plot_id):
    return next((plot for plot in tournament.state['plots'] if plot['id'] == plot_id), None)


def _name(item):
    return item.replace('_', ' ')


def _named(items):
    """Several buildings in one breath: "the treasury", "the treasury and the shipping depot"."""
    return wording.together([f'the {_name(item)}' for item in items])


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


def tournament_summary(tournament, request, *, player_count, is_participant):
    return {
        'id': tournament.pk,
        'title': tournament.title,
        'cover_image': _media_url(tournament.cover_image.name, request),
        'status': tournament.status,
        'starts_at': tournament.starts_at.isoformat(),
        'ends_at': tournament.ends_at.isoformat(),
        'max_players': tournament.max_players if tournament.status == 'finished' else None,
        'player_count': player_count,
        'is_participant': is_participant,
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


def _avatars_of(user_ids, request=None):
    """The current avatar of each listed user, in the order given."""
    avatars = _avatars(user_ids, request)
    return [avatars.get(user_id) for user_id in user_ids]


def _message_view(message, avatars, request=None):
    """A message as its readers get it. Messages sent before a later addition to the chat lack its key."""
    return {
        **message,
        'avatar': avatars.get(message['user_id']),
        'edited_at': message.get('edited_at'),
        'deleted_at': message.get('deleted_at'),
        'reactions': message.get('reactions', []),
        'mentions': message.get('mentions', []),
        'images': [{**image, 'image': _media_url(image['image'], request)} for image in message.get('images', [])],
        'pinned': message.get('pinned'),
        'request_id': message.get('request_id'),
    }


def _conversation(message):
    """The two countries a message is between: one country twice for its own chat."""
    return {message['from_tribe_id'], message['to_tribe_id']}


def _delete_files(names):
    """Remove stored uploads once the change that dropped them is committed."""

    def delete():
        for name in names:
            try:
                default_storage.delete(name)
            except Exception:
                logger.exception('Could not delete Tribes upload %s', name)

    if names:
        transaction.on_commit(delete)


def _message_images(tournament, user, data):
    """The uploads a new message lists, in the order it lists them. Each is the sender's own and not yet sent."""
    image_ids = data.get('image_ids', [])
    if (
        not isinstance(image_ids, list)
        or len(image_ids) > MAX_MESSAGE_IMAGES
        or any(type(image_id) is not int or image_id < 1 for image_id in image_ids)
        or len(set(image_ids)) != len(image_ids)
    ):
        raise ValidationError(f'image_ids must list at most {MAX_MESSAGE_IMAGES} different pictures.')
    if not image_ids:
        return []
    rows = {
        row.pk: row
        for row in MessageImage.objects.select_for_update().filter(
            pk__in=image_ids, tournament=tournament, owner=user, message_id__isnull=True
        )
    }
    if len(rows) != len(image_ids):
        raise ValidationError('A picture of this message is no longer available. Add it again.')
    return [rows[image_id] for image_id in image_ids]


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
    if tournament.setup_locked:
        raise ValidationError('The tournament has started. Its schedule and roster are locked.')
    return tournament


def _configuration(*, title, starts_at, ends_at):
    title = _text({'title': title}, 'title', 120, required=True)
    if starts_at is None or timezone.is_naive(starts_at):
        raise ValidationError('Choose a start time with a time zone.')
    if starts_at <= timezone.now():
        raise ValidationError('The tournament must start in the future.')
    ends_at = ends_at or starts_at + timedelta(days=7)
    if timezone.is_naive(ends_at) or ends_at <= starts_at:
        raise ValidationError('The end time must be after the start time.')
    return {'title': title, 'starts_at': starts_at, 'ends_at': ends_at, 'max_players': None}


def _election_schedule(tournament):
    balance = balance_for(tournament)
    return tournament.starts_at, tournament.ends_at, balance['election_count'], balance['election_seconds']


def _balance_configuration(value):
    try:
        validate_balance_settings(value)
    except ModelValidationError as error:
        raise ValidationError({'balance_settings': error.messages}) from error
    return value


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


def _tag(tournament, message, user, request):
    """Record who a message tags and bring the notifications of those people in line with it."""
    sender, recipient = (
        next((t for t in tournament.state['tribes'] if t['id'] == message[key]), None)
        for key in ('from_tribe_id', 'to_tribe_id')
    )
    sync_mentions(tournament, message, user, sender, recipient, avatar=_media_url(user.avatar.name, request))


def _change_message(tournament, tribe, user, action, data, now, request=None):
    """Edit or delete one's own message, or react to or pin any message of a conversation the tribe is part of.

    Tribe chat and letters to another tribe follow the same rules. An author may reword or take back anything
    they wrote until the tournament ends, a promise to another tribe included: going back on one's word is part
    of the diplomacy. It cannot be done unseen, though. An edit is stamped with its time, and a deleted message
    leaves an empty entry behind in place of its words and pictures. The notifications of the people a message
    tags follow it.

    A pin belongs to the conversation: everyone who reads it sees the pinned messages, and any of them may pin
    a message or take a pin off. Who did so is kept with the pin and in the record of their country.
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
    if action in ('pin_message', 'unpin_message'):
        _pin_message(tournament, tribe, user, message, action == 'pin_message', now)
        return
    if message['user_id'] != user.pk:
        raise PermissionDenied('Only the author can change a message.')
    target = next((t for t in tournament.state['tribes'] if t['id'] == message['to_tribe_id']), None)
    if message['to_tribe_id'] == message['from_tribe_id']:
        written = 'a message in the country chat'
    else:
        written = f'a letter to {target["name"] if target else "a country that has left"}'
    if action == 'edit_message':
        # The pictures of a message stay as they were sent, and a message of pictures needs no words
        text = _text(data, 'text', 2000, required=not message.get('images'))
        if text == message['text']:
            return
        message.update(text=text, edited_at=now.isoformat())
        _log(tournament, tribe['id'], user.pk, f'edited {written}.')
    else:
        MessageImage.objects.filter(tournament=tournament, message_id=message['id']).delete()
        _delete_files([image['image'] for image in message.get('images', [])])
        message.update(text='', edited_at=None, deleted_at=now.isoformat(), reactions=[], images=[])
        message.pop('pinned', None)
        _log(tournament, tribe['id'], user.pk, f'deleted {written}.')
    _tag(tournament, message, user, request)
    unread.revise(tournament, message, request)


def _pin_message(tournament, tribe, user, message, pin, now):
    """Pin a message to the top of its conversation, or take its pin off. Doing either twice changes nothing."""
    if pin == bool(message.get('pinned')):
        return
    if pin:
        pinned = sum(
            1
            for other in tournament.state['messages']
            if other.get('pinned') and _conversation(other) == _conversation(message)
        )
        if pinned >= MAX_PINNED_MESSAGES:
            raise ValidationError(
                f'A conversation keeps at most {MAX_PINNED_MESSAGES} pinned messages. Unpin one first.'
            )
        message['pinned'] = {'at': now.isoformat(), 'user_id': user.pk, 'username': user.username}
    else:
        message.pop('pinned')
    other_id = next((tribe_id for tribe_id in _conversation(message) if tribe_id != tribe['id']), None)
    other = next((t for t in tournament.state['tribes'] if t['id'] == other_id), None)
    if other_id is None:
        place = 'the country chat'
    else:
        place = f'the letters with {other["name"] if other else "a country that has left"}'
    _log(tournament, tribe['id'], user.pk, f'{"pinned" if pin else "unpinned"} a message in {place}.')


def activity_page(user, tournament_id, before=None, request=None):
    try:
        tournament = Tournament.objects.get(pk=tournament_id)
    except Tournament.DoesNotExist:
        raise NotFound('Tournament not found.')
    tribe = _tribe(tournament.state, user.pk, required=False)
    if tribe is None:
        raise PermissionDenied('A country’s record is private to its citizens.')
    return _country_activity(tournament, tribe['id'], before, request)


def _country_activity(tournament, tribe_id, before=None, request=None):
    query = (
        tournament.activity.filter(tribe_id=tribe_id, pk__gte=tournament.state.get('activity_start_id', 0))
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
            'topic': row.topic,
            'created_at': row.created_at.isoformat(),
        }
        for row in rows[:100]
    ]
    return {'results': results, 'next_before': results[-1]['id'] if len(rows) > 100 else None}


TRADES_PAGE = 50


def trades_page(tournament_id, before=None, request=None):
    """The public log of a tournament's market, newest trade first, with how many trades there were and their TNB."""
    tournament = Tournament.objects.filter(pk=tournament_id, gameplay_retired_at__isnull=True).first()
    if tournament is None:
        raise NotFound('Tournament not found.')
    query = tournament.trades.select_related('buyer', 'seller').order_by('-id')
    totals = query.aggregate(count=Count('id'), volume=Sum('total'))
    if before is not None:
        query = query.filter(pk__lt=before)
    rows = list(query[: TRADES_PAGE + 1])

    def side(user, tribe_id, account):
        if account == 'market':
            return None
        return {
            'user_id': user.pk if user else None,
            'username': user.username if user else None,
            'avatar': _media_url(user.avatar.name, request) if user else None,
            'tribe_id': tribe_id,
            'account': account,
        }

    results = [
        {
            'id': row.pk,
            'item': row.item,
            'quantity': row.quantity,
            'price': row.price,
            'total': row.total,
            'buyer': side(row.buyer, row.buyer_tribe_id, row.buyer_account),
            'seller': side(row.seller, row.seller_tribe_id, row.seller_account),
            'created_at': row.created_at.isoformat(),
        }
        for row in rows[:TRADES_PAGE]
    ]
    return {
        'results': results,
        'next_before': results[-1]['id'] if len(rows) > TRADES_PAGE else None,
        'count': totals['count'],
        'volume': totals['volume'] or 0,
    }


def messages_page(user, tournament_id, before=None, request=None, tribe_id=None):
    try:
        tournament = Tournament.objects.get(pk=tournament_id)
    except Tournament.DoesNotExist:
        raise NotFound('Tournament not found.')
    tribe = _tribe(tournament.state, user.pk, required=False)
    if tribe is None:
        raise PermissionDenied('Correspondence is private to the citizens of this tournament’s countries.')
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
    results = [_message_view(row, avatars, request) for row in rows[:100]]
    return {'results': results, 'next_before': results[-1]['id'] if len(rows) > 100 else None}


def upload_message_image(user, tournament_id, image, request=None):
    """Store one picture for a message the player is about to send, and answer with what the message will list."""
    from .accounting import assert_writes_enabled

    assert_writes_enabled()
    tournament = Tournament.objects.filter(pk=tournament_id, gameplay_retired_at__isnull=True).first()
    if tournament is None:
        raise NotFound('Tournament not found.')
    if tournament.status == 'finished' or timezone.now() >= tournament.ends_at:
        raise ValidationError('This tournament has ended.')
    if _tribe(tournament.state, user.pk, required=False) is None:
        raise PermissionDenied('Correspondence is private to the citizens of this tournament’s countries.')
    unsent = MessageImage.objects.filter(tournament=tournament, owner=user, message_id__isnull=True).count()
    if unsent >= MAX_UNSENT_MESSAGE_IMAGES:
        raise ValidationError('You have too many pictures that were not sent with a message. Try again later.')
    try:
        picture, width, height = prepare_message_image(image)
    except ModelValidationError as error:
        raise ValidationError({'image': error.messages}) from error
    row = MessageImage.objects.create(tournament=tournament, owner=user, image=picture, width=width, height=height)
    return {'id': row.pk, 'image': _media_url(row.image.name, request), 'width': width, 'height': height}


def delete_unsent_message_images():
    """Remove the pictures that were uploaded for a message but never sent with one, together with their files."""
    cutoff = timezone.now() - UNSENT_MESSAGE_IMAGE_LIFETIME
    deleted = 0
    for row in MessageImage.objects.filter(message_id__isnull=True, created_at__lt=cutoff).iterator():
        # The row goes first and only while it is still unsent, so a message that lists the picture at this very
        # moment either keeps it with its file or does not get it at all
        removed, _ = MessageImage.objects.filter(pk=row.pk, message_id__isnull=True).delete()
        if not removed:
            continue
        deleted += 1
        try:
            row.image.storage.delete(row.image.name)
        except Exception:
            logger.warning('Could not delete the file of unsent Tribes message image %s', row.pk, exc_info=True)
    return deleted


@transaction.atomic
def mark_messages_read(user, tournament_id, tribe_id, message_id, request=None):
    """Note that the player read a conversation up to a message: the letters another country sent theirs (`tribe_id`
    is that country), or their own country's chat (`tribe_id` is their country). Their place never moves back.
    """
    # Share the send/roster lock so membership, the acknowledged message and the
    # returned count belong to one snapshot. No gameplay advance or full state save.
    from .accounting import assert_writes_enabled

    assert_writes_enabled()
    tournament = _locked_tournament(tournament_id)
    own = _tribe(tournament.state, user.pk, required=False)
    if own is None:
        raise PermissionDenied('Correspondence is private to the citizens of this tournament’s countries.')
    message = next(
        (
            row
            for row in tournament.state['messages']
            if row['id'] == message_id and row['from_tribe_id'] == tribe_id and row['to_tribe_id'] == own['id']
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
    unread.settle(tournament, user, own['id'], tribe_id, request)
    return {
        'diplomacy_unread': unread.diplomacy_unread(tournament, user.pk, own['id']),
        'chat_unread': unread.chat_unread(tournament, user.pk, own['id']),
    }


def new_state():
    return {
        'resource_geography': NATURAL_GROUND,
        'research_version': 1,
        'world_seed': secrets.token_hex(32),
        'next_id': 1,
        'tribes': [],
        'players': {},
        'plots': [],
        'jobs': [],
        'listings': [],
        'contracts': [],
        'messages': [],
        'applications': [],
        'battle': None,
        'attacks': [],
    }


def _leader(tribe, user_id):
    if tribe is None or tribe['leader_id'] != user_id:
        raise PermissionDenied('Only the elected leader may do this.')


def _world_rows(tournament):
    if not hasattr(tournament, '_world_rows'):
        tournament._world_rows = {r.plot_id: r for r in tournament.plot_states.all()}
        tournament._world_saved = {plot_id: _contents(row) for plot_id, row in tournament._world_rows.items()}
    return tournament._world_rows


def _contents(row):
    """A copy of what a plot row holds, to tell later whether it changed."""
    return copy.deepcopy((row.supplies, row.buildings))


def _plot_row(tournament, plot_id):
    rows = _world_rows(tournament)
    if plot_id not in rows:
        rows[plot_id] = world.contents(tournament, plot_id)
        tournament._world_saved[plot_id] = _contents(rows[plot_id])
    return rows[plot_id]


def _save_world(tournament):
    """Write the plot rows that changed since they were read or last written, all in one statement.

    Every request catches the tournament up, and most plots do not change in that time: writing each of them back
    cost a query per plot on every page load.
    """
    rows = _world_rows(tournament)
    saved = tournament._world_saved
    changed = [row for plot_id, row in rows.items() if saved.get(plot_id) != (row.supplies, row.buildings)]
    if not changed:
        return
    now = timezone.now()
    # bulk_update builds a CASE expression per field with a branch per plot, all under the tournament
    # lock. Join each changed row once by primary key and share the timestamp across the batch.
    table = connection.ops.quote_name(PlotState._meta.db_table)
    values = ', '.join(['(%s, %s, %s)'] * len(changed))
    params = [connection.ops.adapt_datetimefield_value(now)]
    for row in changed:
        params.extend(
            (
                row.pk,
                connection.ops.adapt_json_value(row.supplies, None),
                connection.ops.adapt_json_value(row.buildings, None),
            )
        )
    with connection.cursor() as cursor:
        cursor.execute(
            f'UPDATE {table} SET updated_at = %s, supplies = changes.column2, buildings = changes.column3 '
            f'FROM (VALUES {values}) AS changes WHERE {table}.id = changes.column1',
            params,
        )
    for row in changed:
        row.updated_at = now
        saved[row.plot_id] = _contents(row)


def _owned_plot(state, tribe_id, plot_id):
    plot = _find(state['plots'], plot_id, 'Plot')
    if plot['tribe_id'] != tribe_id:
        raise PermissionDenied('Choose a plot owned by your country.')
    return plot


def _entities(tournament, tribe_id=None):
    plots = {p['id']: p for p in tournament.state['plots']}
    return [
        (plots[row.plot_id], row, entity)
        for row in _world_rows(tournament).values()
        if row.plot_id in plots and (tribe_id is None or plots[row.plot_id]['tribe_id'] == tribe_id)
        for entity in row.buildings
    ]


def _building(tournament, tribe, data):
    plot = _owned_plot(tournament.state, tribe['id'], _integer(data, 'plot_id'))
    row = _plot_row(tournament, plot['id'])
    entity = _find(row.buildings, _integer(data, 'building_id'), 'Building')
    return plot, row, entity


def _site(tournament, tribe, item):
    """The country's one building of a kind, with its plot: one of its town buildings, or its furnace or workshop.

    One that is still being built is not there yet.
    """
    return next(
        (
            (plot, entity)
            for plot, _, entity in _entities(tournament, tribe['id'])
            if (entity['item'] == item or (item == 'workshop' and entity['item'] == 'factory'))
            and entity['status'] != 'constructing'
        ),
        (None, None),
    )


def _pack_level(state, user_id):
    """The level of a player's pack. It is theirs alone and goes with them from country to country."""
    return state['players'].get(str(user_id), {}).get('pack_level', 1)


def _capacity(tournament, tribe, user_id, account, item):
    """A pack holds what its own level gives it. All of a country's room comes from the level of its warehouse, or
    of its food store for food: there is no room beyond those two buildings."""
    if account == 'personal':
        return pack_capacity(_pack_level(tournament.state, user_id))
    store = store_for(item)
    _, building = _site(tournament, tribe, store)
    return store_capacity(store, building['level'], tribe.get('starting_population', 0)) if building else 0


def _reserved(tournament, tribe, user_id, account):
    """Goods set aside for queued or running work, by item. They have left the inventory but still take space."""
    reserved = {}
    for job in tournament.state['jobs']:
        owns = job['user_id'] == user_id if account == 'personal' else job['tribe_id'] == tribe['id']
        if owns and job['source'] == account and job['status'] in ('queued', 'working'):
            for key, amount in job['reserved'].items():
                if amount:
                    reserved[key] = reserved.get(key, 0) + amount
    if account == 'tribe':
        # The materials of the item a furnace, workshop or plant is making by itself came out of the warehouse
        for _, _, entity in _entities(tournament, tribe['id']):
            for key, amount in entity.get('order', {}).get('reserved', {}).items():
                reserved[key] = reserved.get(key, 0) + amount
    return reserved


def _used(tournament, tribe, user_id, account, item):
    def same_kind(candidate):
        return account == 'personal' or (candidate in FOOD) == (item in FOOD)

    inventory = _inventory(tournament.state, tribe, user_id, account)
    total = sum(amount for key, amount in inventory.items() if same_kind(key))
    for listing in tournament.state['listings']:
        if listing['kind'] != 'sell' or listing['item'] not in TRADE_ITEMS or listing['account'] != account:
            continue
        owns = listing['user_id'] == user_id if account == 'personal' else listing['tribe_id'] == tribe['id']
        if owns and same_kind(listing['item']):
            total += listing['quantity']
    total += sum(amount for key, amount in _reserved(tournament, tribe, user_id, account).items() if same_kind(key))
    return total


def _room(tournament, tribe, user_id, account, item):
    capacity = _capacity(tournament, tribe, user_id, account, item)
    return max(0, capacity - _used(tournament, tribe, user_id, account, item))


def _deliver(tournament, tribe, user_id, account, item, amount):
    if amount > _room(tournament, tribe, user_id, account, item):
        raise ValidationError(NO_ROOM)
    _items(_inventory(tournament.state, tribe, user_id, account), item, amount)


def _storage(tournament, tribe, user_id, account):
    if account == 'personal':
        return {
            'used': _used(tournament, tribe, user_id, account, 'timber'),
            'capacity': _capacity(tournament, tribe, user_id, account, 'timber'),
        }
    return {
        name: {
            'used': _used(tournament, tribe, user_id, account, item),
            'capacity': _capacity(tournament, tribe, user_id, account, item),
        }
        for name, item in [('materials', 'timber'), ('food', 'wheat')]
    }


def _conserve(tournament):
    held = sum(t['treasury'] for t in tournament.state.get('tribes', []))
    held += sum(
        listing['quantity'] * listing['price']
        for listing in tournament.state.get('listings', [])
        if listing['kind'] == 'buy'
    )
    held += sum(
        j.get('reserved_tnb', 0) for j in tournament.state.get('jobs', []) if j['status'] in ('queued', 'working')
    )
    held += contracts.held(tournament.state)
    if tournament.total_deposited != tournament.total_withdrawn + tournament.system_revenue + held:
        raise RuntimeError('Tribes TNB conservation check failed.')
    from .accounting import verify_accounting

    verify_accounting(tournament)


@transaction.atomic
def create_tournament(
    *, title, starts_at, actor, max_players=None, ends_at=None, cover_image=None, balance_settings=None
):
    from .accounting import assert_writes_enabled

    assert_writes_enabled()
    _require_admin(actor, 'add_tournament')
    # Older callers can still supply max_players. It no longer changes the tournament.
    values = _configuration(title=title, starts_at=starts_at, ends_at=ends_at)
    values['balance_settings'] = _balance_configuration({} if balance_settings is None else balance_settings)
    return Tournament.objects.create(
        **values, state=new_state(), cover_image=prepare_cover_image(cover_image) if cover_image else ''
    )


def _save_tournament_with_cover(tournament, cover_image, *, update_fields=None):
    old_cover = tournament.cover_image.name
    if cover_image is not None:
        tournament.cover_image = prepare_cover_image(cover_image) if cover_image else ''
    tournament.save(update_fields=update_fields)
    if old_cover and old_cover != tournament.cover_image.name:
        transaction.on_commit(lambda: _delete_cover(old_cover))
    return tournament


@transaction.atomic
def update_tournament_card(tournament_id, *, title, actor, cover_image=None):
    """Edit the public card without writing a snapshot of the running game back to the row."""
    from .accounting import assert_writes_enabled

    assert_writes_enabled()
    _require_admin(actor)
    tournament = _locked_tournament(tournament_id)
    if tournament.gameplay_retired_at:
        raise ValidationError('Retired tournaments are read only.')
    tournament.title = _text({'title': title}, 'title', 120, required=True)
    return _save_tournament_with_cover(tournament, cover_image, update_fields=['title', 'cover_image'])


@transaction.atomic
def update_tournament(
    tournament_id, *, title, starts_at, actor, max_players=None, ends_at=None, cover_image=None, balance_settings=None
):
    from .accounting import assert_writes_enabled

    assert_writes_enabled()
    tournament = _editable_tournament(tournament_id, actor)
    values = _configuration(title=title, starts_at=starts_at, ends_at=ends_at)
    if balance_settings is not None:
        values['balance_settings'] = _balance_configuration(balance_settings)
    schedule = _election_schedule(tournament)
    for key, value in values.items():
        setattr(tournament, key, value)
    if _election_schedule(tournament) != schedule:
        from .membership import configure_elections

        for tribe in tournament.state['tribes']:
            if any(e.get('votes') for e in tribe.get('elections', [])):
                raise ValidationError(
                    'Players have already voted, so the start time, end time, election_count and '
                    'election_seconds are locked.'
                )
            configure_elections(tournament, tribe, timezone.now())
    return _save_tournament_with_cover(tournament, cover_image)


@transaction.atomic
def create_country(tournament_id, *, country_code, actor):
    from .accounting import assert_writes_enabled
    from .membership import configure_elections

    assert_writes_enabled()
    tournament = _editable_tournament(tournament_id, actor)
    if country_code not in COUNTRIES or any(t['country_code'] == country_code for t in tournament.state['tribes']):
        raise ValidationError('Choose a country not already in this tournament.')
    template = COUNTRIES[country_code]
    tribe = {
        'id': _id(tournament.state),
        'country_code': country_code,
        'name': template['name'],
        'leader_id': None,
        'members': [],
        'treasury': 0,
        'inventory': {},
        'shelter': 0,
        'hungry': False,
        'starting_population': 0,
        'territory': 0,
        # Only plots settled and goods produced since kickoff break ties on net damage.
        'new_plots': 0,
        'produced': 0,
        'known_recipes': [],
        'emblem': country_code,
        'emblem_image': None,
        'description': '',
        'motto': '',
        'color': ['#46634a', '#b65b45', '#467aaa', '#a778b8', '#b28b32'][len(tournament.state['tribes']) % 5],
    }
    configure_elections(tournament, tribe, timezone.now())
    tournament.state['tribes'].append(tribe)
    tournament.state['plots'] = world_plots(tournament.state['tribes'])
    tournament.save(update_fields=['state'])
    return tournament


@transaction.atomic
def add_participant(tournament_id, user_id, *, actor):
    from .accounting import assert_writes_enabled

    assert_writes_enabled()
    tournament = _editable_tournament(tournament_id, actor)
    if tournament.participants.filter(user_id=user_id).exists():
        return tournament
    user = User.objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        raise ValidationError('Choose an active registered user.')
    participant = TournamentParticipant.objects.create(tournament=tournament, user=user)
    safely_record(record_roster_change, tournament, actor, user_id, kind='enrolled', change_id=participant.pk)
    _player(tournament.state, user)
    tournament.save(update_fields=['state'])
    return tournament


@transaction.atomic
def assign_participant(tournament_id, user_id, tribe_id, *, actor):
    from .accounting import assert_writes_enabled
    from .membership import withdraw_ballots

    assert_writes_enabled()
    tournament = _editable_tournament(tournament_id, actor)
    user = _participant(tournament, user_id)
    target = _find(tournament.state['tribes'], tribe_id, 'Country') if tribe_id else None
    old = _tribe(tournament.state, user_id, required=False)
    if old is target:
        return tournament
    watch = Watch(tournament)
    if old:
        old['members'] = [m for m in old['members'] if m['id'] != user_id]
        old['shelter'] = len(old['members'])
        withdraw_ballots(old, user_id)
    if target:
        target['members'].append({'id': user.pk, 'username': user.username})
        target['shelter'] = len(target['members'])
        # Nobody in the country did this, so the entry stands on its own instead of under the organizer's name
        activity = _log(tournament, target['id'], None, f'The organizer placed {user.username} in {target["name"]}.')
        safely_record(
            record_roster_change,
            tournament,
            actor,
            user_id,
            kind='assigned',
            change_id=activity.pk,
            tribe_id=target['id'],
        )
    watch.report(timezone.now(), actor=actor, action='assign')
    tournament.save(update_fields=['state'])
    return tournament


@transaction.atomic
def remove_participant(tournament_id, user_id, *, actor):
    tournament = assign_participant(tournament_id, user_id, None, actor=actor)
    tournament.participants.filter(user_id=user_id).delete()
    tournament.state['players'].pop(str(user_id), None)
    tournament.save(update_fields=['state'])
    return tournament


@transaction.atomic
def remove_country(tournament_id, tribe_id, *, actor):
    from .accounting import assert_writes_enabled

    assert_writes_enabled()
    tournament = _editable_tournament(tournament_id, actor)
    tribe = _find(tournament.state['tribes'], tribe_id, 'Country')
    watch = Watch(tournament)
    tournament.state['tribes'].remove(tribe)
    tournament.state['plots'] = world_plots(tournament.state['tribes'])
    watch.report(timezone.now(), actor=actor)
    tournament.save(update_fields=['state'])
    return tournament


def _entity(state, item, x, y, *, status, builder_id=None):
    """Something that stands on the tiles of a plot: a building, a defense or a weapon."""
    return {
        'id': _id(state),
        'item': item,
        'x': x,
        'y': y,
        'size': world.footprint(item),
        'level': 1,
        'status': status,
        'stored': 0,
        **({'health': UNITS[item]['damage'], 'armed': True} if item in UNITS and status != 'constructing' else {}),
        **({'health': DEFENSES[item]} if item in DEFENSES and status != 'constructing' else {}),
        **({'health': CAPITAL_HEALTH} if item == CAPITAL and status != 'constructing' else {}),
        **({'health': 50} if BUILDINGS.get(item, {}).get('resource') and status != 'constructing' else {}),
        'builder_id': builder_id,
    }


def _found(tournament, tribe, item, count=1, *, always=False):
    """Stand `count` finished buildings of a kind on the country's home land: together on the capital while it has
    room, clear of mineral veins, then on the rest of the home land.

    A country can hold more citizens than its land has room to house. Its count of houses is not cut short by that:
    the houses that fit stand on the map. A building the country cannot be without is founded with `always`: where
    the home land has no clear ground left for it, it stands on a mineral vein, on the capital first.
    """
    size = world.footprint(item)
    home = world.founding_plots(tournament.state['plots'], tribe)
    for on_veins in (False, True) if always else (False,):
        for plot in home:
            if count <= 0:
                return
            row = _plot_row(tournament, plot['id'])
            for x, y in world.town_sites(tournament, plot, row, size, on_veins=on_veins)[:count]:
                row.buildings.append(_entity(tournament.state, item, x, y, status='ready'))
                count -= 1


def _found_town(tournament, tribe):
    """Give a country its town at kickoff: a warehouse, a food store, a treasury, a shipping depot, a marketplace, a
    town hall and a house for every citizen.

    The capital is chosen here, once, and never changes: the home land plot nearest the middle of the home land that
    has clear ground for the country's buildings, so that they stand together on it. Where no plot has, it is the
    nearest to the middle, and what does not fit stands on the rest of the home land. The country's buildings go up
    before the houses, so a crowded country never runs out of ground for them, and every one of them is founded:
    home land too rich in minerals to have clear ground for them all has the rest standing on its veins.
    """
    home = world.founding_plots(tournament.state['plots'], tribe)
    # Nothing stands anywhere before kickoff, so a plot with no stored contents is empty ground
    rows, empty = _world_rows(tournament), SimpleNamespace(buildings=[])
    roomy = (plot for plot in home if world.holds_town(tournament, plot, rows.get(plot['id'], empty)))
    capital = next(roomy, home[0] if home else None)
    tribe['capital_id'] = capital and capital['id']
    for item in TOWN:
        _found(tournament, tribe, item, always=True)
    _found(tournament, tribe, 'house', tribe['shelter'])


def _complete_towns(tournament):
    """Give every country the town buildings that did not exist yet when its game began.

    A game remembers which town buildings it has founded, so the map is only looked at when the rules name one it
    has not. The new building stands on the capital while that has clear ground for it, on the rest of the home
    land otherwise, and on a mineral vein where no home land has clear ground left.
    """
    state = tournament.state
    if state.get('town') == list(TOWN):
        return
    for tribe in state['tribes']:
        # A country without a capital began before countries had towns, and has none to complete
        if tribe.get('capital_id') is None:
            continue
        standing = {entity['item'] for _, _, entity in _entities(tournament, tribe['id'])}
        for item in TOWN:
            if item not in standing:
                _found(tournament, tribe, item, always=True)
    state['town'] = list(TOWN)


def _start(tournament):
    state = tournament.state
    state['plots'] = world_plots(state['tribes'])
    state['town'] = list(TOWN)
    state['last_produced_at'] = tournament.starts_at.isoformat()
    state['next_upkeep_at'] = (tournament.starts_at + timedelta(hours=1)).isoformat()
    for tribe in state['tribes']:
        tribe['starting_population'] = len(tribe['members'])
        # Founders start with a house each. Later arrivals do not need an empty house.
        tribe['shelter'] = len(tribe['members'])
        _found_town(tournament, tribe)
        tribe['inventory']['bread' if COUNTRIES[tribe['country_code']]['food'] == 'wheat' else 'smoked_fish'] = (
            FOOD_PER_MEMBER_DAY * STARTING_FOOD_DAYS * len(tribe['members'])
        )
        tribe['food_fraction'] = 0
        _log(
            tournament,
            tribe['id'],
            None,
            'The tournament began. Every founding citizen has a house and three days of food.',
        )
    population = sum(len(t['members']) for t in state['tribes'])
    opening_stock = OPENING_STOCK if population else {}
    for item, (per_player, price) in opening_stock.items():
        state['listings'].append(
            {
                'id': _id(state),
                'kind': 'sell',
                'item': item,
                'quantity': per_player * population,
                'price': price,
                'user_id': None,
                'tribe_id': None,
                'account': 'tribe',
            }
        )
    tournament.status = 'active'


def _produced(tournament, tribe, amount):
    """Count goods a country has brought into being: gathered, made by a production building or crafted.

    The running total places countries that are level on score and on new plots. It only grows: goods that are
    later used up, traded away or lost still count as produced.
    """
    if not amount:
        return
    if not isinstance(tribe, dict):
        tribe = _find(tournament.state['tribes'], tribe, 'Country')
    tribe['produced'] = tribe.get('produced', 0) + amount


def initialize_new_plots(tribes, jobs):
    """Recover claims for tournaments already under way when the tiebreaker changed.

    A completed settlement records the country that acquired the plot, even if the citizen has since moved.
    Starting land and fishing grounds have no settlement job.
    """
    if all('new_plots' in tribe for tribe in tribes):
        return
    settled = Counter(job['tribe_id'] for job in jobs if job['kind'] == 'settle' and job['status'] == 'completed')
    for tribe in tribes:
        tribe['new_plots'] = settled[tribe['id']]


def _count_territory(tournament):
    """Total territory includes starting plots as well as all new claims."""
    held = Counter(plot['tribe_id'] for plot in tournament.state['plots'])
    for tribe in tournament.state['tribes']:
        tribe['territory'] = held.get(tribe['id'], 0)


def _count_production(tournament):
    """Give every country of a tournament that began before goods were counted what it has produced so far.

    What was produced before now was only kept for each citizen and each building's standing work, so a country
    starts from what its present citizens gathered and crafted and what its buildings made by themselves. From here
    on every unit is counted.
    """
    state = tournament.state
    behind = [tribe for tribe in state['tribes'] if 'produced' not in tribe]
    if not behind:
        return
    goods = (*RESOURCES, *CRAFTED)
    for tribe in behind:
        made = sum(
            state['players'].get(str(member['id']), {}).get('production', {}).get(item, 0)
            for member in tribe['members']
            for item in goods
        )
        made += sum(entity.get('order', {}).get('made', 0) for _, _, entity in _entities(tournament, tribe['id']))
        tribe.setdefault('produced', made)


def _share_supply(remaining, capacity, regrowth, consumers, seconds):
    """Integrate constant-rate consumers until depletion or a building fills.

    Fractional harvest belongs to the consumer and is removed from the supply
    immediately. This makes splitting the same elapsed time across HTTP polls
    give the same allocations, including when a supply runs dry mid-interval.
    """
    pending = seconds
    while pending > 1e-8:
        active = [consumer for consumer in consumers if consumer['room'] > 1e-8]
        demand = sum(consumer['rate'] for consumer in active)
        if not demand:
            return min(capacity, remaining + regrowth * pending)
        if remaining < 1e-8:
            remaining = 0
        multiplier = min(1, regrowth / demand) if not remaining else 1
        step = pending
        if remaining and demand > regrowth:
            step = min(step, remaining / (demand - regrowth))
        if multiplier:
            step = min(step, *(consumer['room'] / (consumer['rate'] * multiplier) for consumer in active))
        extracted = 0
        for consumer in active:
            amount = min(consumer['room'], consumer['rate'] * multiplier * step)
            consumer['harvest'] += amount
            consumer['room'] -= amount
            extracted += amount
            if consumer['room'] <= 1e-8:
                # How far into the interval this consumer ran out of room
                consumer['filled_after'] = seconds - pending + step
        remaining = max(0, min(capacity, remaining + regrowth * step - extracted))
        pending = max(0, pending - step)
    return remaining


def _gather_room(tournament, tribe, job):
    """How much more a gather can bring in before its gatherer's pack is full. Gathered goods go nowhere else."""
    return _room(tournament, tribe, job['user_id'], 'personal', job['item']) - job.get('fraction', 0)


def _gather_rate(tribe, inventory, item):
    tool = 'axe' if item == 'timber' else 'pickaxe' if item in ('iron_ore', 'coal', 'stone') else None
    bonus = 2 if tool and inventory.get(tool, 0) else 1
    hunger = 0.5 if tribe['hungry'] and item not in ('wheat', 'fish') else 1
    return 10 * bonus * hunger / 3600


def _harvest_groups(tournament, start, *, read_only=False):
    """Everything that draws on each plot's supply of each resource from `start`: production buildings with room left
    in them, and gatherers with room left in their pack. Supplies nobody draws on are listed too, because they grow
    back."""
    plots = {plot['id']: plot for plot in tournament.state['plots']}
    countries = {tribe['id']: tribe for tribe in tournament.state['tribes']}
    groups = {}

    def group(plot_id, resource):
        row = (
            _world_rows(tournament).get(plot_id, SimpleNamespace(supplies={}))
            if read_only
            else _plot_row(tournament, plot_id)
        )
        supply = world.supply(tournament, plots[plot_id], resource)
        return groups.setdefault(
            (plot_id, resource),
            {'row': row, 'supply': supply, 'consumers': [], 'tribe_id': plots[plot_id]['tribe_id']},
        )

    for plot, row, entity in _entities(tournament):
        if entity['status'] == 'constructing' or combat.health(entity) == 0:
            continue
        # A building on a plot whose ground does not hold its resource has nothing to work
        supply = world.supply_for(tournament, plot, entity)
        if not supply:
            continue
        room = 100 * entity['level'] - entity['stored'] - entity.get('fraction', 0)
        if room <= 1e-8:
            continue
        resource = supply['resource']
        if resource == 'uranium_ore':
            continue
        # What the building makes an hour: so much for each tile of its ground that it works
        rate = world.pace(tournament, plot, row, entity, supply)
        if rate <= 0:
            continue
        hunger = 0.5 if countries[plot['tribe_id']]['hungry'] and resource not in ('wheat', 'fish') else 1
        group(plot['id'], resource)['consumers'].append(
            {
                'entity': entity,
                'rate': rate * hunger / 3600,
                'room': room,
                'harvest': 0,
            }
        )
    for job in tournament.state['jobs']:
        if job['kind'] != 'gather' or job['status'] not in ('queued', 'working'):
            continue
        if not parse_datetime(job['start_at']) <= start < parse_datetime(job['end_at']):
            continue
        room = _gather_room(tournament, countries[job['tribe_id']], job)
        if room <= 1e-8:
            continue
        if job['item'] == 'uranium_ore':
            continue
        inventory = tournament.state['players'][str(job['user_id'])]['inventory']
        group(job['plot_id'], job['item'])['consumers'].append(
            {
                'job': job,
                'rate': _gather_rate(countries[job['tribe_id']], inventory, job['item']),
                'room': room,
                'harvest': 0,
            }
        )
    # Supplies recover even when no gathering or building currently uses them.
    for plot_id, row in list(_world_rows(tournament).items()):
        for resource in row.supplies:
            group(plot_id, resource)
    return groups


def _share_groups(groups, seconds):
    """Share every supply among what draws on it for `seconds`. Answers what is left in each."""
    return {
        key: _share_supply(
            bundle['row'].supplies.get(bundle['supply']['resource'], bundle['supply']['capacity']),
            bundle['supply']['capacity'],
            bundle['supply']['regrowth'] / 3600 if bundle['supply']['renewable'] else 0,
            bundle['consumers'],
            seconds,
        )
        for key, bundle in groups.items()
    }


def _uranium_consumers(tournament, start, *, read_only=False):
    consumers = []
    for plot, row, entity in _entities(tournament):
        if entity['item'] != 'uranium_mine' or entity['status'] == 'constructing' or not combat.health(entity):
            continue
        supply = world.supply_for(tournament, plot, entity)
        if not supply or entity['stored'] >= 100 * entity['level']:
            continue
        if row.supplies.get('uranium_ore', supply['capacity']) < 1:
            continue
        consumers.append(
            {
                'plot': plot,
                'row': row,
                'tracker': entity,
                'entity': entity,
                'identity': f'mine:{entity["id"]}',
                'level': entity['level'],
            }
        )
    for job in tournament.state['jobs']:
        if job['kind'] != 'gather' or job['item'] != 'uranium_ore' or job['status'] not in ('queued', 'working'):
            continue
        if not parse_datetime(job['start_at']) <= start < parse_datetime(job['end_at']):
            continue
        tribe = _find(tournament.state['tribes'], job['tribe_id'], 'Country')
        if _gather_room(tournament, tribe, job) < 1:
            continue
        plot = _plot(tournament, job['plot_id'])
        supply = world.supply(tournament, plot, 'uranium_ore')
        row = _world_rows(tournament).get(plot['id']) if read_only else _plot_row(tournament, plot['id'])
        if not supply or (row.supplies.get('uranium_ore', supply['capacity']) if row else supply['capacity']) < 1:
            continue
        player = tournament.state['players'][str(job['user_id'])]
        tracker = (
            player.get('uranium_searches', {}).get(str(plot['id']), {})
            if read_only
            else player.setdefault('uranium_searches', {}).setdefault(str(plot['id']), {})
        )
        consumers.append(
            {
                'plot': plot,
                'row': row,
                'tracker': tracker,
                'job': job,
                'identity': f'gather:{job["user_id"]}:{plot["id"]}',
                'level': None,
            }
        )
    return consumers


def _produce_uranium(tournament, consumers, seconds):
    for consumer in sorted(consumers, key=lambda c: c['identity']):
        plot, row = consumer['plot'], consumer['row']
        supply = world.supply(tournament, plot, 'uranium_ore')
        remaining = row.supplies.get('uranium_ore', supply['capacity'])
        if remaining < 1:
            continue
        if not uranium.advance(
            consumer['tracker'],
            seconds,
            seed=tournament.state['world_seed'],
            identity=consumer['identity'],
            level=consumer['level'],
        ):
            continue
        row.supplies['uranium_ore'] = remaining - 1
        tribe = _find(tournament.state['tribes'], plot['tribe_id'], 'Country')
        tribe['uranium_finds'] = tribe.get('uranium_finds', 0) + 1
        _produced(tournament, tribe, 1)
        if 'entity' in consumer:
            consumer['entity']['stored'] += 1
            user_id = None
        else:
            job = consumer['job']
            user_id = job['user_id']
            player = tournament.state['players'][str(user_id)]
            _items(player['inventory'], 'uranium_ore', 1)
            _items(player['production'], 'uranium_ore', 1)
            job['completed'] += 1
        _log(tournament, tribe['id'], user_id, f'found 1 uranium ore on {wording.plot_name(plot)}.', 'work')


def _produce_harvest(tournament, start, end):
    """Harvest from `start` until `end`, or until a gatherer's pack fills if that comes first. Answers when it stopped.

    A gather ends the moment its pack is full, and the gatherer's next work starts then. Stopping the clock at that
    moment keeps the outcome the same however often the tournament is caught up.
    """
    uranium_consumers = _uranium_consumers(tournament, start)
    if uranium_consumers:
        end = min(end, start + timedelta(seconds=min(uranium.seconds_to_roll(c['tracker']) for c in uranium_consumers)))
    groups = _harvest_groups(tournament, start)
    seconds = (end - start).total_seconds()
    left = _share_groups(groups, seconds)
    filled = [
        consumer['filled_after']
        for bundle in groups.values()
        for consumer in bundle['consumers']
        if 'job' in consumer and 'filled_after' in consumer
    ]
    if filled and min(filled) < seconds - 1e-6:
        # Rounded up to the clock's precision, so the pack is full when the clock stops. A moment that is a whole
        # microsecond but for the noise of the arithmetic stays that microsecond.
        end = min(end, start + timedelta(microseconds=math.ceil(min(filled) * 1_000_000 - 1e-3)))
        groups = _harvest_groups(tournament, start)
        left = _share_groups(groups, (end - start).total_seconds())
    for key, bundle in groups.items():
        bundle['row'].supplies[bundle['supply']['resource']] = left[key]
        for consumer in bundle['consumers']:
            entry = consumer.get('entity', consumer.get('job'))
            raw = entry.get('fraction', 0) + consumer['harvest']
            amount = math.floor(raw + 1e-9)
            entry['fraction'] = max(0, raw - amount)
            if 'entity' in consumer:
                entry['stored'] += amount
                _produced(tournament, bundle['tribe_id'], amount)
            else:
                # Gathered goods arrive in the gatherer's pack as they are gathered, and never anywhere else
                player = tournament.state['players'][str(entry['user_id'])]
                _items(player['inventory'], entry['item'], amount)
                entry['completed'] += amount
                _items(player['production'], entry['item'], amount)
                _produced(tournament, entry['tribe_id'], amount)
    _produce_uranium(tournament, uranium_consumers, (end - start).total_seconds())
    return end


def _stop_full_gathers(tournament, at):
    """End every gather under way whose gatherer's pack has no room left.

    The gather ends early and keeps what it brought in. It does not resume: the gatherer makes room and queues
    another. The rest of their queue moves up to start at once.
    """
    for job in sorted(tournament.state['jobs'], key=lambda j: (j['start_at'], j['id'])):
        if job['kind'] != 'gather' or job['status'] not in ('queued', 'working'):
            continue
        if not parse_datetime(job['start_at']) <= at < parse_datetime(job['end_at']):
            continue
        tribe = _find(tournament.state['tribes'], job['tribe_id'], 'Country')
        if _gather_room(tournament, tribe, job) > 1e-8:
            continue
        # Preserve the original work duration for jobs already live before this field existed.
        job.setdefault(
            'planned_duration_seconds',
            (parse_datetime(job['end_at']) - parse_datetime(job['start_at'])).total_seconds(),
        )
        job.update(status='completed', stopped='pack_full', end_at=at.isoformat(), fraction=0)
        _log(tournament, tribe['id'], job['user_id'], wording.stopped(job), 'work')
        _pull_forward(tournament, job['user_id'], at)


def _complete_job(tournament, tribe, job):
    level = None
    if job['kind'] == 'research':
        tribe['known_recipes'] = sorted(research.known_recipes(tribe) | {job['item']})
        for country in tournament.state['tribes']:
            _log(tournament, country['id'], None, f'{tribe["name"]} can now make {_name(job["item"])}.', 'work')
    elif job['kind'] == 'settle':
        plot = _find(tournament.state['plots'], job['plot_id'], 'Plot')
        plot['tribe_id'] = tribe['id']
        tribe['new_plots'] += 1
        tournament.system_revenue += job['reserved_tnb']
        job['reserved_tnb'] = 0
    elif job['kind'] in ('build', 'upgrade'):
        # A building, a defense or a weapon: each was put on its tiles when the work was queued, and stands there
        row = _plot_row(tournament, job['plot_id'])
        entity = _find(row.buildings, job['building_id'], 'Building')
        if job['kind'] == 'upgrade':
            before = combat.health(entity)
            if job.get('upgrade_to'):
                entity['item'] = job['upgrade_to']
                entity['level'] = 1
            else:
                entity['level'] += 1
            level = entity['level']
            if before is not None:
                entity['health'] = before + 50 if before else 0
        entity['status'] = 'ready'
        combat.normalize(entity)
        if job['item'] == 'house' and job['kind'] == 'build':
            tribe['shelter'] += 1
    elif job['kind'] in ('repair', 'rearm'):
        row = _plot_row(tournament, job['plot_id'])
        entity = _find(row.buildings, job['building_id'], 'Building')
        entity.pop('recovery_job_id', None)
        if job['kind'] == 'repair':
            entity['health'] = min(combat.maximum_health(entity), combat.health(entity) + job['repair_health'])
        else:
            entity['armed'] = True
    if job['kind'] not in ('gather', 'craft'):
        job['completed'] = job['quantity']
        if job['kind'] not in ('settle', 'repair', 'rearm', 'research'):
            _items(tournament.state['players'][str(job['user_id'])]['production'], job['item'], 1)
    job['status'] = 'completed'
    job['reserved'] = {}
    _log(
        tournament,
        tribe['id'],
        job['user_id'],
        wording.finished(job, _plot(tournament, job.get('plot_id')), level),
        'land' if job['kind'] == 'settle' else 'work',
    )


def _byproduct(tribe, item, made):
    """The sulfur that refining fuel gives off: one with every fifth fuel.

    It is counted across batches, citizens and the refinery's own standing work, so splitting five fuel into five
    jobs never loses the sulfur.
    """
    if item != 'fuel':
        return 0
    sulfur, tribe['refinery_fuel_remainder'] = divmod(tribe.get('refinery_fuel_remainder', 0) + made, 5)
    return sulfur


def _seconds_each(job):
    """How long each item of a crafting job takes: the pace set when it was queued. Work queued before jobs kept
    their pace took the recipe's own time."""
    return job.get('seconds_each', RECIPES[job['item']]['seconds'])


def _produce_jobs(tournament, start, end):
    for job in sorted(tournament.state['jobs'], key=lambda j: (j['start_at'], j['id'])):
        if job['status'] not in ('queued', 'working'):
            continue
        begins, finishes = parse_datetime(job['start_at']), parse_datetime(job['end_at'])
        left, right = max(start, begins), min(end, finishes)
        if right <= left:
            continue
        tribe = _find(tournament.state['tribes'], job['tribe_id'], 'Country')
        job['status'] = 'working'
        if job['kind'] == 'craft':
            produced = min(job['quantity'], int((right - begins).total_seconds() // _seconds_each(job)))
            delta = produced - job['completed']
            if delta:
                for item, amount in RECIPES[job['item']]['inputs'].items():
                    job['reserved'][item] -= amount * delta
                # Each finished item goes back to where its materials came from and takes their place there. A recipe
                # never makes more than it uses, in the same kind of store, so the item always fits: no room is
                # checked, and nothing spills into another store or is lost.
                _items(_inventory(tournament.state, tribe, job['user_id'], job['source']), job['item'], delta)
                job['completed'] = produced
                _items(tournament.state['players'][str(job['user_id'])]['production'], job['item'], delta)
                sulfur = _byproduct(tribe, job['item'], delta)
                if sulfur:
                    _items(_inventory(tournament.state, tribe, job['user_id'], job['source']), 'sulfur', sulfur)
                    _items(tournament.state['players'][str(job['user_id'])]['production'], 'sulfur', sulfur)
                _produced(tournament, tribe, delta + sulfur)
        if end >= finishes:
            _complete_job(tournament, tribe, job)


def _haul_areas(tournament):
    """The ground each country's finished wagon yards cover, by country."""
    areas = {}
    for plot, _, entity in _entities(tournament):
        if entity['item'] == 'wagon_yard' and entity['status'] != 'constructing':
            areas.setdefault(plot['tribe_id'], []).append(world.haul_area(plot, entity))
    return areas


def _hauled(areas, plot, entity):
    """Whether a wagon yard's wagons come for what this production building makes."""
    return any(world.within(area, plot, entity) for area in areas)


def _fullest(entity):
    """Orders production buildings for collecting: the fullest first, so one that has stopped starts again first."""
    return (-entity['stored'] / (100 * entity['level']), -entity['stored'], entity['id'])


def _haul(tournament):
    """Bring in what waits in every production building that a wagon yard reaches: into the warehouse, or into the
    food store from a farm or dock.

    Wagons do what a citizen collecting by hand does. They take what the store has room for, the fullest building
    first, and what does not fit stays where it is. A building they serve stops only when its store is full.
    """
    yards = _haul_areas(tournament)
    if not yards:
        return
    waiting = {}
    for plot, _, entity in _entities(tournament):
        areas = yards.get(plot['tribe_id'])
        if areas and entity.get('stored') and entity['status'] != 'constructing' and _feeds(entity):
            if _hauled(areas, plot, entity):
                waiting.setdefault(plot['tribe_id'], []).append(entity)
    for tribe in tournament.state['tribes']:
        room = {}
        for entity in sorted(waiting.get(tribe['id'], ()), key=_fullest):
            resource = BUILDINGS[entity['item']]['resource']
            store = store_for(resource)
            if store not in room:
                room[store] = _room(tournament, tribe, None, 'tribe', resource)
            amount = min(entity['stored'], room[store])
            if amount:
                _items(tribe['inventory'], resource, amount)
                entity['stored'] -= amount
                room[store] -= amount


def _order_missing(tribe, item):
    """What the warehouse is short of for one more of an item, by material."""
    held = tribe['inventory']
    return {
        key: amount - held.get(key, 0) for key, amount in RECIPES[item]['inputs'].items() if held.get(key, 0) < amount
    }


def _begin_order(tribe, entity):
    """Start the next item of a building's standing work, if one is wanted and its materials are in the warehouse.

    The materials leave the warehouse when the item is begun, and still take up their room there until it is done.
    Answers whether an item is under way.
    """
    order = entity['order']
    if order['reserved']:
        return True
    item = order['item']
    if tribe['inventory'].get(item, 0) >= order['keep'] or _order_missing(tribe, item):
        order['progress'] = 0
        return False
    for key, amount in RECIPES[item]['inputs'].items():
        _items(tribe['inventory'], key, -amount)
    order.update(reserved=dict(RECIPES[item]['inputs']), progress=0)
    return True


def _work_orders(tournament, seconds):
    """Carry on the standing work of every furnace, workshop and plant for `seconds`.

    A building with standing work makes one of its goods over and over out of the warehouse, at the pace of its
    level, with nobody queueing it. Each finished item goes into the warehouse and the next is begun at once. The
    building rests while the warehouse holds as many as it was told to keep, and waits while a material is missing.
    """
    countries = {tribe['id']: tribe for tribe in tournament.state['tribes']}
    for plot, _, entity in sorted(_entities(tournament), key=lambda found: found[2]['id']):
        if 'order' not in entity or entity['status'] == 'constructing':
            continue
        tribe, order, left = countries[plot['tribe_id']], entity['order'], seconds
        each = work_seconds(order['item'], entity['level'])
        while _begin_order(tribe, entity):
            if order['progress'] + left < each - 1e-6:
                order['progress'] = round(order['progress'] + left, 6)
                break
            left -= max(0, each - order['progress'])
            # The item takes the place of its materials in the warehouse, so it always fits
            order.update(reserved={}, progress=0, made=order['made'] + 1)
            _items(tribe['inventory'], order['item'], 1)
            sulfur = _byproduct(tribe, order['item'], 1)
            if sulfur:
                _items(tribe['inventory'], 'sulfur', sulfur)
            _produced(tournament, tribe, 1 + sulfur)


def _release_order(tribe, entity):
    """End a building's standing work. The materials of the item it was making go back to the warehouse."""
    order = entity.pop('order', None)
    for key, amount in (order or {}).get('reserved', {}).items():
        _items(tribe['inventory'], key, amount)
    return order


def _standing(tribe, entity):
    """A building's standing work as its country is shown it: what it keeps making, and whether it is making one
    now, resting because the warehouse holds enough, or waiting for a material."""
    order = entity.get('order')
    if not order:
        return None
    item = order['item']
    held = tribe['inventory'].get(item, 0)
    state = 'working' if order['reserved'] else 'kept' if held >= order['keep'] else 'waiting'
    return {
        'item': item,
        'keep': order['keep'],
        'held': held,
        'state': state,
        'missing': _order_missing(tribe, item) if state == 'waiting' else {},
        'seconds_each': work_seconds(item, entity['level']),
        'progress': round(order['progress']),
        'made': order['made'],
        'user_id': order['user_id'],
    }


def _set_order(tournament, tribe, user, data):
    """Tell a furnace, workshop or plant what to keep making by itself, or to stop.

    Any citizen may. The building works from the warehouse, as much as its level allows, until the warehouse holds
    the amount it was told to keep.
    """
    plot, _, entity = _building(tournament, tribe, data)
    makes = STANDING_ORDERS.get(entity['item'])
    building = f'the {_name(entity["item"])}'
    if not makes or entity['status'] == 'constructing':
        raise ValidationError('Choose a finished furnace, workshop or plant: a building that goods are made at.')
    previous = entity.get('order')
    if data.get('item') in (None, ''):
        if not previous:
            raise ValidationError(f'{building.capitalize()} is not making anything by itself.')
        _release_order(tribe, entity)
        made = wording.plural(previous['item'])
        _log(tournament, tribe['id'], user.pk, f'stopped {building} making {made} by itself.', 'work')
        return f'{building.capitalize()} stopped making {made}.'
    item = _choice(data, 'item', makes)
    if item not in research.known_recipes(tribe):
        raise ValidationError(
            f'Research {_name(item)} at {research.level_name(RECIPES[item]["research_level"])} first.'
        )
    keep = _integer(data, 'keep', maximum=1_000_000)
    if previous and previous['item'] == item:
        # Only the amount to keep changed: the item under way carries on
        previous.update(keep=keep, user_id=user.pk)
    else:
        _release_order(tribe, entity)
        entity['order'] = {'item': item, 'keep': keep, 'progress': 0, 'reserved': {}, 'made': 0, 'user_id': user.pk}
    _begin_order(tribe, entity)
    made = wording.plural(item)
    text = f'set {building} to keep making {made} until the warehouse holds {keep:,}.'
    _log(tournament, tribe['id'], user.pk, text, 'work')
    return f'{building.capitalize()} keeps making {made} until the warehouse holds {keep:,}.'


def _refresh_hunger(tournament):
    if tournament.status != 'active':
        return
    for tribe in tournament.state['tribes']:
        hungry = sum(tribe['inventory'].get(item, 0) for item in MEALS) == 0
        if hungry != tribe['hungry']:
            tribe['hungry'] = hungry
            _log(
                tournament,
                tribe['id'],
                None,
                wording.HUNGRY if hungry else wording.FED,
            )


def _upkeep(tournament):
    for tribe in tournament.state['tribes']:
        # Fractional hourly meals persist so small countries pay the same three per day.
        owed = tribe.get('food_fraction', 0) + len(asset_members(tribe)) * FOOD_PER_MEMBER_DAY / 24
        whole = math.floor(owed + 1e-9)
        tribe['food_fraction'] = max(0, owed - whole)
        for item in MEALS:
            available = tribe['inventory'].get(item, 0)
            eaten = min(available, whole)
            tribe['inventory'][item] = available - eaten
            whole -= eaten
        hungry = whole > 0 or sum(tribe['inventory'].get(i, 0) for i in MEALS) == 0
        if hungry != tribe['hungry']:
            _log(
                tournament,
                tribe['id'],
                None,
                wording.HUNGRY if hungry else wording.FED,
            )
        tribe['hungry'] = hungry


def _produce(tournament, until):
    previous = {j['id'] for j in tournament.state['jobs'] if j['status'] == 'completed'}
    start = parse_datetime(tournament.state['last_produced_at'])
    _refresh_hunger(tournament)
    while start < until:
        _stop_full_gathers(tournament, start)
        _land_attacks(tournament, start)
        boundaries = [until, parse_datetime(tournament.state['next_upkeep_at'])]
        boundaries.extend(
            parse_datetime(a['lands_at'])
            for a in tournament.state.get('attacks', [])
            if a['status'] == 'in_flight' and parse_datetime(a['lands_at']) > start
        )
        for job in tournament.state['jobs']:
            if job['status'] in ('queued', 'working'):
                boundaries.extend(
                    parse_datetime(job[k]) for k in ('start_at', 'end_at') if parse_datetime(job[k]) > start
                )
                if job['kind'] == 'craft':
                    next_item = parse_datetime(job['start_at']) + timedelta(
                        seconds=_seconds_each(job) * (job['completed'] + 1)
                    )
                    if next_item > start:
                        boundaries.append(next_item)
        # Wagons empty the buildings they reach before the hour's harvest, so a building they serve stops only when
        # the store it feeds is full
        _haul(tournament)
        end = _produce_harvest(tournament, start, min(t for t in boundaries if t > start))
        _produce_jobs(tournament, start, end)
        _work_orders(tournament, (end - start).total_seconds())
        _land_attacks(tournament, end)
        _refresh_hunger(tournament)
        if end >= parse_datetime(tournament.state['next_upkeep_at']):
            _upkeep(tournament)
            tournament.state['next_upkeep_at'] = (end + timedelta(hours=1)).isoformat()
        start = end
    _haul(tournament)
    _stop_full_gathers(tournament, until)
    tournament.state['last_produced_at'] = until.isoformat()
    completed = [j for j in tournament.state['jobs'] if j['status'] == 'completed' and j['id'] not in previous]
    if completed:
        safely_record(record_completed_work, tournament, completed)


def _units(tournament):
    """Show all finished units on their plots, including those listed for sale."""
    leaders = {tribe['id']: tribe['leader_id'] for tribe in tournament.state['tribes']}
    return [
        {
            **entity,
            'tribe_id': plot['tribe_id'],
            'plot_id': plot['id'],
            'quantity': 1,
            'controller_id': leaders[plot['tribe_id']],
        }
        for plot, row, entity in _entities(tournament)
        if entity['status'] == 'ready' and (entity['item'] in UNITS or entity['item'] in DEFENSES)
    ]


def _finish(tournament):
    from .accounting import lock_revenue_fund, transfer_tournament_revenue

    lock_revenue_fund()
    state = tournament.state
    for job in state['jobs']:
        if job['status'] in ('queued', 'working'):
            _cancel(tournament, _find(state['tribes'], job['tribe_id'], 'Country'), job, leaving=False)
    # Final standings freeze the attacks already resolved; there is no extra battle at the cutoff.
    state['battle'] = {'standings': combat.standings(state), 'attacks': []}
    refunds = {}
    for listing in state['listings']:
        if listing['kind'] != 'buy' or not listing['quantity']:
            continue
        amount = listing['quantity'] * listing['price']
        if listing['account'] == 'tribe':
            _find(state['tribes'], listing['tribe_id'], 'Country')['treasury'] += amount
        else:
            refunds[listing['user_id']] = refunds.get(listing['user_id'], 0) + amount
        listing['quantity'] = 0
    # What the job board still holds goes back before the treasuries are shared out
    contracts.settle(tournament, refunds)
    for tribe in state['tribes']:
        members = sorted(m['id'] for m in asset_members(tribe))
        if not members and tribe['treasury']:
            raise RuntimeError('A country with treasury funds must retain a member for settlement.')
        if members:
            share, remainder = divmod(tribe['treasury'], len(members))
            for index, user_id in enumerate(members):
                refunds[user_id] = refunds.get(user_id, 0) + share + int(index < remainder)
        left = tribe['treasury']
        tribe['treasury'] = 0
        split = (
            f' The {wording.tnb(left)} left in the treasury was split equally among eligible citizens.' if left else ''
        )
        _log(tournament, tribe['id'], None, f'The tournament ended.{split}')
    if any(refunds.values()):
        wallets = _wallets(tournament, refunds)
        for user_id, amount in sorted(refunds.items()):
            if amount:
                _money(tournament, wallets[user_id], -amount, 'tournament_refund')
    tournament.status = 'finished'
    tournament.save()
    transfer_tournament_revenue(tournament)
    # What each citizen takes into their career is written down with the result
    career.record_finished(tournament)


def _advance(tournament, now):
    from .accounting import processing_enabled
    from .membership import advance_elections, open_extra_election
    from .overthrow import advance_overthrows

    if not processing_enabled():
        return
    if tournament.status == 'finished' or tournament.gameplay_retired_at:
        return
    if not tournament.state.get('research_version'):
        # Existing tournaments keep the recipes they could already make; new tournaments begin at the Start tier.
        for tribe in tournament.state['tribes']:
            tribe['known_recipes'] = sorted(research.known_recipes(tribe) | set(LEGACY_RECIPES))
        tournament.state['research_version'] = 1
    watch = Watch(tournament)
    starting = tournament.status == 'upcoming' and now >= tournament.starts_at
    # No automatic moves or charges for old applications. Watch settles their notifications under this lock.
    for row in tournament.state.get('applications', []):
        if row['kind'] == 'application' and row['status'] == 'pending':
            row['status'] = 'cancelled'
    # Even countries with no founding citizens can welcome players after kickoff.
    if starting:
        for tribe in tournament.state['tribes']:
            # The default schedule has a single ballot which closes at kickoff.
            if len(tribe['elections']) == 1 and not tribe['elections'][0]['closed']:
                open_extra_election(tournament, tribe, tournament.starts_at)
    advance_elections(tournament, min(now, tournament.ends_at))
    advance_overthrows(tournament, min(now, tournament.ends_at))
    if starting:
        _start(tournament)
    if tournament.status == 'active':
        tournament.state.setdefault('attacks', [])
        _complete_towns(tournament)
        # A tournament under way when capitals were given health gets it here, in full, the next time it advances
        for _, _, entity in _entities(tournament):
            combat.normalize(entity)
        initialize_new_plots(tournament.state['tribes'], tournament.state['jobs'])
        _count_production(tournament)
        _produce(tournament, min(now, tournament.ends_at))
        # After the work is done, so land settled just now is counted
        _count_territory(tournament)
        if now >= tournament.ends_at:
            _finish(tournament)
    watch.report(now)
    _conserve(tournament)
    _save_world(tournament)
    tournament.save()


@transaction.atomic
def advance_tournament(tournament_id):
    tournament = _locked_tournament(tournament_id)
    _advance(tournament, timezone.now())
    return tournament


def sweep_tournaments():
    from .accounting import processing_enabled

    if not processing_enabled():
        return {'processed': [], 'failed': [], 'paused': True}
    processed, failed = [], []
    for tournament_id in Tournament.objects.exclude(status='finished').values_list('pk', flat=True):
        try:
            advance_tournament(tournament_id)
        except Exception:
            logger.exception('Could not advance country tournament %s', tournament_id)
            failed.append(tournament_id)
        else:
            processed.append(tournament_id)
    # A tournament that ended before careers were kept, or whose careers could not be written then, is caught up here
    career.record_pending()
    return {'processed': processed, 'failed': failed}


def _queue_research(tournament, tribe, user, data, now):
    item = _choice(data, 'item', RECIPES)
    known = research.known_recipes(tribe)
    if item in known:
        raise ValidationError('Your country already knows this recipe.')
    plot, school = _site(tournament, tribe, 'school')
    level = RECIPES[item].get('research_level', 0)
    if school is None or school['level'] < level:
        raise ValidationError(f'This recipe requires {research.level_name(level)}.')
    missing = research.missing_prerequisites(known, RECIPES[item]['inputs'])
    if missing:
        raise ValidationError(f'Research the ingredients first: {", ".join(map(_name, missing))}.')
    if any(
        job['tribe_id'] == tribe['id'] and job['kind'] == 'research' and job['status'] in ('queued', 'working')
        for job in tournament.state['jobs']
    ):
        raise ValidationError('Your country can research only one recipe at a time.')
    source = _choice(data, 'source', ('personal', 'tribe'), 'tribe')
    seconds = balance_for(tournament)['research_seconds'][level - 1]
    waiting = [j for j in tournament.state['jobs'] if j['user_id'] == user.pk and j['status'] in ('queued', 'working')]
    start = max([now, *[parse_datetime(j['end_at']) for j in waiting]])
    end = start + timedelta(seconds=seconds)
    if end > tournament.ends_at or (end - now).total_seconds() > QUEUE_SECONDS:
        raise ValidationError('Research must finish before the tournament ends and within a 24-hour queue.')
    inputs = RECIPES[item]['inputs'].copy()
    inventory = _inventory(tournament.state, tribe, user.pk, source)
    for ingredient, amount in inputs.items():
        _items(inventory, ingredient, -amount, wording.store(source, ingredient, owner='your'))
    job = {
        'id': _id(tournament.state),
        'user_id': user.pk,
        'tribe_id': tribe['id'],
        'kind': 'research',
        'item': item,
        'quantity': 1,
        'completed': 0,
        'planned_duration_seconds': seconds,
        'plot_id': plot['id'],
        'facility_id': school['id'],
        'start_at': start.isoformat(),
        'end_at': end.isoformat(),
        'status': 'working' if start == now else 'queued',
        'source': source,
        'destination': None,
        'reserved': inputs,
        'reserved_tnb': 0,
        'fraction': 0,
    }
    tournament.state['jobs'].append(job)
    _log(tournament, tribe['id'], user.pk, f'queued research into {_name(item)}.', 'work')


def _queue(tournament, tribe, user, data, now, *, record=True):
    """Queue gathering, crafting, building or an upgrade. Work that is part of a larger order is recorded with it.

    Goods are crafted: they go into a pack or a country store. Whatever stands on a tile (a building, a defense or a
    weapon) is built on that tile. Gathered goods go into the gatherer's pack, and crafted goods back to the place
    their materials came from, so no work chooses where its output is delivered.
    """
    kind = _choice(data, 'kind', ('gather', 'craft', 'build', 'upgrade', 'repair', 'rearm', 'research'))
    if kind == 'research':
        return _queue_research(tournament, tribe, user, data, now)
    if kind in ('repair', 'rearm'):
        return _queue_recovery(tournament, tribe, user, data, now)
    item = _choice(data, 'item', RESOURCES if kind == 'gather' else RECIPES) if kind != 'upgrade' else None
    quantity = _integer(data, 'quantity', maximum=1000, default=1)
    # Gathering uses no materials. All of the materials of other work come from one place.
    source = 'personal' if kind == 'gather' else _choice(data, 'source', ('personal', 'tribe'), 'tribe')
    if kind in ('craft', 'build') and (kind == 'build') != (item in PLACED):
        raise ValidationError(
            'Choose build for a building, defense or weapon, which is built on its tile, and craft for goods.'
        )
    # Hand work happens nowhere in particular, and furnace and workshop work at that building
    plot = _owned_plot(tournament.state, tribe['id'], _integer(data, 'plot_id')) if kind != 'craft' else None
    row = _plot_row(tournament, plot['id']) if plot else None
    entity = facility = None
    if kind == 'upgrade':
        entity = _find(row.buildings, _integer(data, 'building_id'), 'Building')
        factory_conversion = entity['item'] == 'workshop' and data.get('item') == 'factory'
        maximum_level = BUILDINGS.get(entity['item'], {}).get('max_level', MAX_BUILDING_LEVEL)
        if (
            entity['item'] not in BUILDINGS
            or entity['item'] in ('house', *UNLEVELLED)
            or entity['status'] != 'ready'
            or (entity['level'] >= maximum_level and not factory_conversion)
            or combat.health(entity) == 0
            or entity.get('recovery_job_id')
        ):
            raise ValidationError(
                f'Choose a finished building below its maximum level. Houses, {_named(UNLEVELLED)} do not upgrade.'
            )
        item = entity['item']
        quantity = 1
        seconds = 3600 * entity['level']
        inputs = {key: value * entity['level'] for key, value in RECIPES[item]['inputs'].items()}
        if item == 'school':
            upgrade = research.school_upgrade(balance_for(tournament), entity['level'])
            inputs, seconds = upgrade['inputs'].copy(), upgrade['seconds']
            missing = research.missing_prerequisites(research.known_recipes(tribe), inputs)
            if missing:
                raise ValidationError(f'Research the upgrade ingredients first: {", ".join(map(_name, missing))}.')
        elif factory_conversion:
            if 'factory' not in research.known_recipes(tribe):
                raise ValidationError('Research the factory before upgrading the workshop.')
            item = 'factory'
            inputs, seconds = RECIPES[item]['inputs'].copy(), RECIPES[item]['seconds']
    elif kind == 'gather':
        quantity = _integer(data, 'hours', maximum=24, default=1) * 10 if 'hours' in data else quantity
        seconds = quantity * 360
        inputs = {}
    else:
        if kind == 'build' and quantity != 1:
            raise ValidationError('Place one building, defense or weapon at a time.')
        if item in TOWN:
            raise ValidationError(
                f'Every country has one {_name(item)}, on its capital since kickoff. Another cannot be built.'
            )
        if item not in research.known_recipes(tribe):
            raise ValidationError(
                f'Research {_name(item)} at {research.level_name(RECIPES[item]["research_level"])} first.'
            )
        if item == 'factory':
            raise ValidationError('Upgrade the workshop into a factory instead of building a separate factory.')
        if item == 'workshop' and any(e['item'] == 'factory' for _, _, e in _entities(tournament, tribe['id'])):
            raise ValidationError('Your factory already includes the country’s workshop.')
        if item in FACILITIES and any(e['item'] == item for _, _, e in _entities(tournament, tribe['id'])):
            raise ValidationError(f'Your country already has a {_name(item)}. It can have only one.')
        recipe = RECIPES[item]
        level = 1
        if recipe['facility']:
            facility_plot, facility = _site(tournament, tribe, recipe['facility'])
            if facility is None:
                raise ValidationError(f'Your country needs a finished {recipe["facility"]}.')
            level = facility['level']
            if kind == 'craft':
                # The job is worked at that building. What is built needs the building but rises on its own tile.
                plot = facility_plot
            else:
                facility = None
        # Work that needs a furnace or a workshop goes as fast as that building's level when it is queued, for its
        # whole run: an upgrade that finishes later speeds up only the work queued after it
        each = work_seconds(item, level)
        seconds = each * quantity
        inputs = {key: value * quantity for key, value in recipe['inputs'].items()}
        if item == 'school':
            inputs = balance_for(tournament)['school_costs']['1'].copy()
    waiting = [j for j in tournament.state['jobs'] if j['user_id'] == user.pk and j['status'] in ('queued', 'working')]
    start = max([now, *[parse_datetime(j['end_at']) for j in waiting]])
    end = start + timedelta(seconds=seconds)
    if end > tournament.ends_at or (end - now).total_seconds() > QUEUE_SECONDS:
        raise ValidationError('Work must finish before the tournament ends and within a 24-hour queue.')
    job = {
        'id': _id(tournament.state),
        'user_id': user.pk,
        'tribe_id': tribe['id'],
        'kind': kind,
        'item': item,
        'quantity': quantity,
        'completed': 0,
        'planned_duration_seconds': seconds,
        'plot_id': plot['id'] if plot else None,
        'start_at': start.isoformat(),
        'end_at': end.isoformat(),
        'status': 'working' if start == now else 'queued',
        'source': source,
        # Where the goods arrive. What is built or upgraded stands on its plot and arrives nowhere.
        'destination': source if kind in ('gather', 'craft') else None,
        'reserved': inputs.copy(),
        'reserved_tnb': 0,
        'fraction': 0,
    }
    if kind == 'gather':
        # A gather works the plot's whole supply of the resource, wherever on the plot it lies
        if world.supply(tournament, plot, item) is None:
            raise ValidationError('Choose a resource present on this plot.')
        carried = tournament.state['players'][str(user.pk)]['inventory']
        tool = 'axe' if item == 'timber' else 'pickaxe' if item in ('stone', 'iron_ore', 'coal') else None
        if item == 'uranium_ore':
            job['chance_based'] = True
        else:
            job['expected_amount'] = quantity * (2 if tool and carried.get(tool, 0) else 1)
    elif kind == 'upgrade':
        entity['status'] = 'upgrading'
        job['building_id'] = entity['id']
        if factory_conversion:
            job['upgrade_to'] = 'factory'
    elif kind == 'build':
        x, y = _integer(data, 'tile_x', minimum=0, maximum=15), _integer(data, 'tile_y', minimum=0, maximum=15)
        world.validate_placement(tournament, plot, item, x, y, row)
        entity = _entity(tournament.state, item, x, y, status='constructing', builder_id=user.pk)
        row.buildings.append(entity)
        job['building_id'] = entity['id']
    elif facility:
        job['facility_id'] = facility['id']
    if kind == 'craft':
        job['seconds_each'] = each
    inventory = _inventory(tournament.state, tribe, user.pk, source)
    for key, value in inputs.items():
        _items(inventory, key, -value, wording.store(source, key, owner='your'))
    tournament.state['jobs'].append(job)
    if record:
        text = f'queued {wording.job(job, plot, entity["level"] + 1 if kind == "upgrade" else None)}.'
        _log(tournament, tribe['id'], user.pk, text, 'work')


def _queue_builds(tournament, tribe, user, data, now):
    """Queue the same building, defense or weapon on several places of one plot, in the order they are given.

    Each is work of its own with its own materials, exactly as if it had been queued alone, so any of them can be
    cancelled or finished early by itself. Either all of them are queued or none is: the first that cannot be
    refuses the order, and everything before it is undone with the action.
    """
    item = _choice(data, 'item', PLACED)
    places = _rows(data, 'tiles', BULK_LIMIT)
    plot = _owned_plot(tournament.state, tribe['id'], _integer(data, 'plot_id'))
    order = {'kind': 'build', 'item': item, 'plot_id': plot['id'], 'source': data.get('source', 'tribe')}
    for place in places:
        corner = {'tile_x': place.get('tile_x'), 'tile_y': place.get('tile_y')}
        _queue(tournament, tribe, user, {**order, **corner}, now, record=False)
    _log(tournament, tribe['id'], user.pk, f'queued {wording.standing([(item, plot)] * len(places))}.', 'work')


def _unstarted(state, user_id, now):
    """The player's work that has not begun, in the order it is due to run."""
    return sorted(
        (
            job
            for job in state['jobs']
            if job['user_id'] == user_id and job['status'] == 'queued' and parse_datetime(job['start_at']) > now
        ),
        key=lambda job: (job['start_at'], job['id']),
    )


def _close_ranks(tournament, user_id, order, now):
    """Run the player's unstarted work back to back in the given order, straight after the work under way.

    Nothing moves unless every job still ends within the queue and before the tournament does.
    """
    under_way = [
        job
        for job in tournament.state['jobs']
        if job['user_id'] == user_id
        and job['status'] in ('working', 'queued')
        and parse_datetime(job['start_at']) <= now
    ]
    cursor = max([now, *[parse_datetime(job['end_at']) for job in under_way]])
    times = []
    for job in order:
        finish = cursor + (parse_datetime(job['end_at']) - parse_datetime(job['start_at']))
        if finish > tournament.ends_at or (finish - now).total_seconds() > QUEUE_SECONDS:
            raise ValidationError('Reordered work must finish within 24 hours and before tournament end.')
        times.append((job, cursor, finish))
        cursor = finish
    for job, start, finish in times:
        job.update(
            start_at=start.isoformat(), end_at=finish.isoformat(), status='working' if start == now else 'queued'
        )


def _pull_forward(tournament, user_id, now):
    """Move a player's waiting work up into the time that cancelled or finished work has left empty.

    New work always starts after the last job, so a gap would sit idle and still count against the queue.
    """
    try:
        _close_ranks(tournament, user_id, _unstarted(tournament.state, user_id, now), now)
    except ValidationError:
        # Work only ever moves earlier here. If the times on record still cannot be closed up, they are kept.
        pass


def _release(job, *, leaving):
    """What stopping a job gives back, and what is lost with it.

    Unused materials go back to the store they were taken from and claim TNB goes back to the treasury. A member who
    leaves the country gets nothing back into their pack: the pack materials of their unfinished work are lost.
    """
    refunded = not leaving or job['source'] == 'tribe'
    return {
        'returned': dict(job['reserved']) if refunded else {},
        'returned_tnb': job.get('reserved_tnb') or 0,
        'lost': {} if refunded else dict(job['reserved']),
    }


def _refund(job):
    """What its player gets back for cancelling a job now, read from the rules the cancellation itself follows."""
    release = _release(job, leaving=False)
    return {
        'items': {item: amount for item, amount in release['returned'].items() if amount},
        'tnb': release['returned_tnb'],
    }


def _stop(tournament, tribe, job, *, leaving):
    """Stop a job, give back what it did not use and clear its site. Answers what went back."""
    if job['status'] not in ('queued', 'working'):
        raise ValidationError('This work is already complete or cancelled.')
    release = _release(job, leaving=leaving)
    if release['returned']:
        inventory = _inventory(tournament.state, tribe, job['user_id'], job['source'])
        # Reserved materials already occupied this exact storage space.
        for item, amount in release['returned'].items():
            _items(inventory, item, amount)
    tribe['treasury'] += release['returned_tnb']
    if job.get('building_id'):
        row = _plot_row(tournament, job['plot_id'])
        entity = _find(row.buildings, job['building_id'], 'Building')
        if job['kind'] == 'upgrade':
            entity['status'] = 'ready'
        elif job['kind'] in ('repair', 'rearm'):
            entity.pop('recovery_job_id', None)
        else:
            row.buildings.remove(entity)
    job.update(status='cancelled', reserved={}, reserved_tnb=0)
    return release


def _cancel(tournament, tribe, job, *, leaving):
    release = _stop(tournament, tribe, job, leaving=leaving)
    work = wording.job(job, _plot(tournament, job.get('plot_id')))
    text = f'left the country with {work} unfinished. It was cancelled.' if leaving else f'cancelled {work}.'
    if job['kind'] == 'settle':
        text += ' What was set aside for it went back to the country.'
    elif release['returned']:
        text += f' The unused materials went back to {wording.store(job["source"], list(release["returned"]))}.'
    _log(tournament, tribe['id'], job['user_id'], text, 'land' if job['kind'] == 'settle' else 'work')


def _cancel_builds(tournament, tribe, user, data, now):
    """Call off several of the player's own construction sites at once.

    Work goes on while the player decides, so a site that has been finished in the meantime is left standing and
    the answer says so. It does not keep the others from being called off.
    """
    jobs = [_find(tournament.state['jobs'], job_id, 'Job') for job_id in _integers(data, 'job_ids', BULK_LIMIT)]
    if any(job['user_id'] != user.pk for job in jobs):
        raise PermissionDenied('Only the player doing the work can cancel it.')
    if any(job['kind'] != 'build' for job in jobs):
        raise ValidationError('Only buildings, defenses and weapons under construction are cancelled together.')
    unfinished = [job for job in jobs if job['status'] in ('queued', 'working')]
    if not unfinished:
        raise ValidationError('This work is already complete or cancelled.')
    stores = {}
    for job in unfinished:
        stores.setdefault(job['source'], {}).update(_stop(tournament, tribe, job, leaving=False)['returned'])
    _pull_forward(tournament, user.pk, now)
    work = wording.standing([(job['item'], _plot(tournament, job['plot_id'])) for job in unfinished])
    back = wording.together([wording.store(source, list(items)) for source, items in sorted(stores.items())])
    _log(tournament, tribe['id'], user.pk, f'cancelled {work}. The unused materials went back to {back}.', 'work')
    done = len(jobs) - len(unfinished)
    if done:
        others = 'The other was' if done == 1 else 'The others were'
        return f'Cancelled {len(unfinished)} of {len(jobs)}. {others} no longer under construction.'


def _membership_work(tournament, tribe, user_id):
    """A member's unfinished work in this country. All of it stops when they leave."""
    return [
        job
        for job in tournament.state['jobs']
        if job['user_id'] == user_id and job['tribe_id'] == tribe['id'] and job['status'] in ('queued', 'working')
    ]


def _cancel_membership_work(tournament, tribe, user_id):
    # perform_action has already caught all work up to now under the same lock.
    for job in _membership_work(tournament, tribe, user_id):
        _cancel(tournament, tribe, job, leaving=True)


def _removal_preview(tournament, tribe, member):
    """What removing a member would stop, give back and destroy, read from the rules the removal itself follows."""
    work, returned, lost, returned_tnb = [], {}, {}, 0
    for job in sorted(_membership_work(tournament, tribe, member['id']), key=lambda j: (j['start_at'], j['id'])):
        release = _release(job, leaving=True)
        row = {key: value for key, value in job.items() if key not in PRIVATE_JOB_KEYS}
        # The same branches as _cancel: an upgrade leaves its building standing, any other site is cleared
        if job['kind'] == 'settle':
            row['outcome'] = 'claim_dropped'
        elif job['kind'] in ('upgrade', 'repair', 'rearm'):
            row['outcome'] = 'upgrade_stopped'
            buildings = _plot_row(tournament, job['plot_id']).buildings
            row['level'] = _find(buildings, job['building_id'], 'Building')['level']
        elif job.get('building_id'):
            row['outcome'] = 'site_cleared'
        else:
            row['outcome'] = 'stopped'
        for key, total in (('returned', returned), ('lost', lost)):
            row[key] = {item: amount for item, amount in release[key].items() if amount}
            for item, amount in row[key].items():
                total[item] = total.get(item, 0) + amount
        row['returned_tnb'] = release['returned_tnb']
        returned_tnb += release['returned_tnb']
        work.append(row)
    return {
        'member': {'id': member['id'], 'username': member['username']},
        'work': work,
        'returned': returned,
        'returned_tnb': returned_tnb,
        'lost': lost,
    }


def _move_job(tournament, user, data, now):
    """Reorder only this player's unstarted work; reservations stay attached."""
    job = _find(tournament.state['jobs'], _integer(data, 'job_id'), 'Job')
    if job['user_id'] != user.pk:
        raise PermissionDenied('Only the player who queued this work can reorder it.')
    if job['status'] != 'queued' or parse_datetime(job['start_at']) <= now:
        raise ValidationError('Only work that has not started can be moved.')
    queue = _unstarted(tournament.state, user.pk, now)
    before = None
    if data.get('before_job_id') is not None:
        before = _find(queue, _integer(data, 'before_job_id'), 'Queued job')
        if before is job:
            raise ValidationError('Choose a different job to move this one before.')
    queue.remove(job)
    queue.insert(queue.index(before) if before else len(queue), job)
    _close_ranks(tournament, user.pk, queue, now)


def _settle(tournament, tribe, user, data, now):
    state = tournament.state
    plot = _find(state['plots'], _integer(data, 'plot_id'), 'Plot')
    if plot['tribe_id'] is not None or any(
        j['kind'] == 'settle' and j['plot_id'] == plot['id'] and j['status'] in ('queued', 'working')
        for j in state['jobs']
    ):
        raise ValidationError('This plot is owned or already claimed.')
    if not any(p['tribe_id'] == tribe['id'] and distance(p, plot) == 1 for p in state['plots']):
        raise ValidationError('New land or sea must touch your country.')
    rules = balance_for(tournament)
    costs = rules['land_costs']
    if tribe['treasury'] < costs['tnb']:
        raise ValidationError('Not enough TNB in the treasury.')
    waiting = [j for j in state['jobs'] if j['user_id'] == user.pk and j['status'] in ('queued', 'working')]
    start = max([now, *[parse_datetime(j['end_at']) for j in waiting]])
    end = start + timedelta(seconds=rules['settlement_seconds'])
    if end > tournament.ends_at or (end - now).total_seconds() > QUEUE_SECONDS:
        raise ValidationError('Claim must finish within your queue and before the tournament ends.')
    inputs = {k: v for k, v in costs.items() if k != 'tnb'}
    for item, amount in inputs.items():
        _items(tribe['inventory'], item, -amount)
    tribe['treasury'] -= costs['tnb']
    state['jobs'].append(
        {
            'id': _id(state),
            'user_id': user.pk,
            'tribe_id': tribe['id'],
            'kind': 'settle',
            'item': 'land',
            'quantity': 1,
            'completed': 0,
            'planned_duration_seconds': rules['settlement_seconds'],
            'plot_id': plot['id'],
            'start_at': start.isoformat(),
            'end_at': end.isoformat(),
            'status': 'working' if start == now else 'queued',
            'source': 'tribe',
            'destination': None,
            'reserved': inputs,
            'reserved_tnb': costs['tnb'],
        }
    )
    _log(
        tournament,
        tribe['id'],
        user.pk,
        f'started a claim on {wording.plot_name(plot)}. Its cost is set aside until it is settled.',
        'land',
    )


def _can_finish_early(job):
    """Whether TNB can finish this work at once: anything that is built on a tile of the map.

    That is a building or its upgrade, a defense or a weapon. Gathering, crafting and land claims run their time.
    """
    return job['kind'] in ('build', 'upgrade', 'repair', 'rearm') and job['item'] in PLACED


def _finish_price(job, now):
    """What finishing construction at once costs: 1 TNB for each minute until the work is due to end.

    Work that still waits in its builder's queue is charged for that wait as well, because paying skips it. A started
    minute counts as a whole one and the least is 1 TNB.
    """
    return max(1, math.ceil((parse_datetime(job['end_at']) - now).total_seconds() / 60))


def _raze(tournament, tribe, row, entity):
    """Take something finished off the map for good, if it is allowed to go."""
    _movable(tournament, entity)
    if entity['item'] in ('house', 'school', *TOWN):
        raise ValidationError(f'Houses, the school, {_named(TOWN)} cannot be demolished.')
    if entity['status'] != 'ready' or entity.get('listing_id'):
        raise ValidationError('Only what is finished and not listed for sale can be demolished.')
    if entity['item'] in FACILITIES and any(
        job.get('facility_id') == entity['id'] and job['status'] in ('queued', 'working')
        for job in tournament.state['jobs']
    ):
        raise ValidationError(
            f'Work is queued or running at the {_name(entity["item"])}. '
            'It can be demolished once that work is finished or cancelled.'
        )
    # The materials of an item it was making by itself were never used: they go back to the warehouse
    _release_order(tribe, entity)
    row.buildings.remove(entity)


def _demolish_buildings(tournament, tribe, user, data):
    """Demolish several things on one plot. Nothing is refunded, so if one of them may not go, none does."""
    _leader(tribe, user.pk)
    plot = _owned_plot(tournament.state, tribe['id'], _integer(data, 'plot_id'))
    row = _plot_row(tournament, plot['id'])
    ids = _integers(data, 'building_ids', BULK_LIMIT)
    entities = [_find(row.buildings, building_id, 'Building') for building_id in ids]
    for entity in entities:
        _raze(tournament, tribe, row, entity)
    gone = wording.standing([(entity['item'], plot) for entity in entities])
    _log(tournament, tribe['id'], user.pk, f'demolished {gone}. Nothing was refunded.', 'land')


def _manage_building(tournament, tribe, user, action, data, now):
    if action == 'speed_up':
        job = _find(tournament.state['jobs'], _integer(data, 'job_id'), 'Job')
        if job['tribe_id'] != tribe['id'] or not _can_finish_early(job):
            raise ValidationError(
                'Only construction on the map can be finished early with TNB: '
                'a building or its upgrade, a defense or a weapon.'
            )
        if job['status'] not in ('queued', 'working'):
            raise ValidationError('This building work is already finished.')
        price = _finish_price(job, now)
        # The price follows the queue, so it can rise after it was shown: the builder may have moved the work later.
        # A payer who names the price they agreed to is never charged more than that.
        if data.get('max_price') is not None and price > _integer(data, 'max_price'):
            raise ValidationError(
                f'Finishing the {_name(job["item"])} now costs {price} TNB, more than the {data["max_price"]} TNB '
                'you agreed to. Nothing was paid. Check the new price and confirm again.'
            )
        account = _choice(data, 'account', ('personal', 'tribe'), 'personal')
        wallets = _wallets(tournament, [user.pk]) if account == 'personal' else {}
        _pay(tournament, tribe, user.pk, account, price, wallets, 'construction_speed_up')
        tournament.system_revenue += price
        job.setdefault(
            'planned_duration_seconds',
            (parse_datetime(job['end_at']) - parse_datetime(job['start_at'])).total_seconds(),
        )
        job['end_at'] = now.isoformat()
        _complete_job(tournament, tribe, job)
        # Any citizen may pay, but the time that is freed belongs to the builder's queue
        _pull_forward(tournament, job['user_id'], now)
        work = wording.job(job, _plot(tournament, job.get('plot_id')))
        paid = f'{wording.tnb(price)} from {wording.purse(account)}'
        _log(tournament, tribe['id'], user.pk, f'paid {paid} to finish {work} at once.', 'work')
        return
    plot, row, entity = _building(tournament, tribe, data)
    if action == 'demolish_building':
        _leader(tribe, user.pk)
        _raze(tournament, tribe, row, entity)
        _log(
            tournament,
            tribe['id'],
            user.pk,
            f'demolished the {_name(entity["item"])} on {wording.plot_name(plot)}. Nothing was refunded.',
            'land',
        )
    else:
        resource = BUILDINGS.get(entity['item'], {}).get('resource')
        if not resource or entity['status'] == 'constructing':
            raise ValidationError('Choose a completed production building.')
        amount = _collect(tournament, tribe, user.pk, entity)
        building = f'the {_name(entity["item"])} on {wording.plot_name(plot)}'
        store = wording.store('tribe', resource)
        left = wording.amount(resource, entity['stored'])
        if amount:
            text = f'collected {wording.amount(resource, amount)} from {building}.'
            notice = f'Collected {wording.amount(resource, amount)} into {store}.'
            if entity['stored']:
                text += f' The rest did not fit in {store}.'
                notice += f' {left.capitalize()} stayed in the {_name(entity["item"])}: {store} is full.'
            _log(tournament, tribe['id'], user.pk, text, 'work')
            return notice
        if entity['stored']:
            text = f'found no room in {store} for the {_name(resource)} in {building}.'
            _log(tournament, tribe['id'], user.pk, text, 'work')
            return f'Nothing was collected: {store} is full. {left.capitalize()} stayed in the {_name(entity["item"])}.'
        return f'The {_name(entity["item"])} has nothing to collect yet.'


def _feeds(entity):
    """The country store a production building's output is collected into. None for any other building."""
    resource = BUILDINGS.get(entity['item'], {}).get('resource')
    return store_for(resource) if resource else None


def _collect(tournament, tribe, user_id, entity, limit=None):
    """Move what fits of a production building's output into the warehouse, or into the food store from a farm or
    dock. What does not fit stays in the building, and nothing is ever collected into a pack. Answers how much moved.
    """
    resource = BUILDINGS[entity['item']]['resource']
    amount = min(entity['stored'], _room(tournament, tribe, user_id, 'tribe', resource))
    if limit is not None:
        amount = min(amount, limit)
    _items(tribe['inventory'], resource, amount)
    entity['stored'] -= amount
    return amount


def _collect_all(tournament, tribe, user, data, *, item=None):
    """Collect one resource, everything for a store, or everything for both stores.

    The fullest building goes first, so buildings that have stopped for lack of room start producing again first.
    Answers what to tell the citizen who collected: what moved, and what stayed behind and why.
    """
    remaining = None
    if item is not None:
        stores = (store_for(item),)
        if 'quantity' in data:
            remaining = _integer(data, 'quantity')
    elif data.get('store') is None:
        stores = tuple(STORE_ROOM)
    else:
        stores = (_choice(data, 'store', tuple(STORE_ROOM)),)
    waiting = [
        entity
        for _, _, entity in _entities(tournament, tribe['id'])
        if entity['stored']
        and entity['status'] != 'constructing'
        and _feeds(entity) in stores
        and (item is None or BUILDINGS[entity['item']]['resource'] == item)
    ]
    if not waiting:
        if item is not None:
            raise ValidationError(f'No building has {_name(item)} waiting to collect.')
        where = f'for the {_name(stores[0])}' if len(stores) == 1 else 'to be collected'
        raise ValidationError(f'No building has anything waiting {where}.')
    waiting.sort(key=_fullest)
    collected, emptied, left, full = {}, 0, {}, set()
    for entity in waiting:
        resource = BUILDINGS[entity['item']]['resource']
        amount = _collect(tournament, tribe, user.pk, entity, limit=remaining)
        if amount:
            collected[resource] = collected.get(resource, 0) + amount
            emptied += 1
            if remaining is not None:
                remaining -= amount
                if not remaining:
                    # The order is complete. Leftover stock does not imply the store is full.
                    break
        if entity['stored']:
            left[resource] = left.get(resource, 0) + entity['stored']
            full.add(_feeds(entity))
    # One store asked for is named whatever happened. Asked for both, the record names only the stores goods went
    # into, and the ones that ran out of room.
    if len(stores) == 1:
        into = filled = f'the {_name(stores[0])}'
    else:
        into = _named([store for store in stores if any(store_for(item) == store for item in collected)] or stores)
        filled = _named([store for store in stores if store in full] or stores)
    buildings = 'a building' if emptied == 1 else f'{emptied:,} buildings'
    is_full = 'is full' if len(stores) == 1 or len(full) == 1 else 'are full'
    if collected:
        text = f'collected {wording.goods(collected)} from {buildings} into {into}.'
        notice = f'Collected {wording.goods(collected)} into {into}.'
        if left:
            stayed = f' {wording.goods(left).capitalize()} stayed in the buildings: {filled} {is_full}.'
            text, notice = text + stayed, notice + stayed
    else:
        owner = 'its' if len(stores) == 1 else 'their'
        text = f'found no room in {filled} for the {wording.goods(left)} waiting in {owner} buildings.'
        notice = (
            f'Nothing was collected: {filled} {is_full}. {wording.goods(left).capitalize()} stayed in the buildings.'
        )
    _log(tournament, tribe['id'], user.pk, text, 'work')
    return notice


def _unit(tournament, unit_id):
    result = next(
        ((p, r, e) for p, r, e in _entities(tournament) if e['id'] == unit_id and e['item'] in (*UNITS, *DEFENSES)),
        None,
    )
    if not result:
        raise NotFound('Weapon or defense not found.')
    return result


def _public_health(tournament, entity, tribe_id, *, levels=None):
    facility = RECIPES.get(entity['item'], {}).get('facility')
    if not facility:
        return combat.public_health(tournament, entity)
    # Units built at the same facility share its current level for this snapshot only.
    if levels is None:
        levels = {}
    key = (tribe_id, facility)
    if key not in levels:
        tribe = _find(tournament.state['tribes'], tribe_id, 'Country')
        _, site = _site(tournament, tribe, facility)
        levels[key] = site['level'] if site else 1
    return combat.public_health(tournament, entity, facility_level=levels[key])


def _queue_recovery(tournament, tribe, user, data, now):
    kind = _choice(data, 'kind', ('repair', 'rearm'))
    plot, _, entity = _building(tournament, tribe, data)
    if entity['item'] == CAPITAL:
        raise ValidationError('A capital cannot be repaired. Defenses on its plot are what protect it.')
    terms = _public_health(tournament, entity, tribe['id'])[kind]
    if terms is None:
        raise ValidationError('Choose a finished, unlisted thing that needs this work and has no recovery job queued.')
    source = _choice(data, 'source', ('personal', 'tribe'), 'tribe')
    waiting = [j for j in tournament.state['jobs'] if j['user_id'] == user.pk and j['status'] in ('queued', 'working')]
    start = max([now, *[parse_datetime(j['end_at']) for j in waiting]])
    end = start + timedelta(seconds=terms['seconds'])
    if end > tournament.ends_at or (end - now).total_seconds() > QUEUE_SECONDS:
        raise ValidationError('Work must finish before the tournament ends and within a 24-hour queue.')
    job = {
        'id': _id(tournament.state),
        'user_id': user.pk,
        'tribe_id': tribe['id'],
        'kind': kind,
        'item': entity['item'],
        'quantity': 1,
        'completed': 0,
        'planned_duration_seconds': terms['seconds'],
        'plot_id': plot['id'],
        'building_id': entity['id'],
        'start_at': start.isoformat(),
        'end_at': end.isoformat(),
        'status': 'working' if start == now else 'queued',
        'source': source,
        'destination': None,
        'reserved': terms['inputs'].copy(),
        'reserved_tnb': 0,
    }
    if kind == 'repair':
        job['repair_health'] = combat.maximum_health(entity) - combat.health(entity)
    inventory = _inventory(tournament.state, tribe, user.pk, source)
    for item, amount in terms['inputs'].items():
        _items(inventory, item, -amount, wording.store(source, item, owner='your'))
    entity['recovery_job_id'] = job['id']
    tournament.state['jobs'].append(job)
    _log(tournament, tribe['id'], user.pk, f'queued {wording.job(job, plot)}.', 'work')


def _attack_selection(tournament, tribe, user, data, now):
    _leader(tribe, user.pk)
    if tournament.status != 'active':
        raise ValidationError('Attacks can only be launched during an active tournament.')
    target_id = _integer(data, 'target_id')
    target_entry = next(((p, r, e) for p, r, e in _entities(tournament) if e['id'] == target_id), None)
    if target_entry is None:
        raise NotFound('Target not found.')
    target_plot, target_row, target = target_entry
    if target_plot['tribe_id'] in (None, tribe['id']) or not combat.targetable(target):
        raise ValidationError('Choose a rival capital, finished weapon or production building with health remaining.')
    ids = data.get('unit_ids')
    if not isinstance(ids, list) or not ids or any(type(value) is not int or value < 1 for value in ids):
        raise ValidationError('Choose at least one weapon ID.')
    if len(set(ids)) != len(ids):
        raise ValidationError('A weapon can only be sent once in an attack.')
    weapons, furthest, ammunition = [], 0, {}
    for unit_id in ids:
        plot, _, entity = _unit(tournament, unit_id)
        if (
            plot['tribe_id'] != tribe['id']
            or entity['item'] not in UNITS
            or entity['status'] != 'ready'
            or not combat.health(entity)
            or not entity.get('armed', True)
            or entity.get('listing_id')
        ):
            raise ValidationError('Every weapon must be finished, armed, working, unlisted and owned by your country.')
        steps = distance(plot, target_plot)
        if not UNITS[entity['item']].get('unlimited_range') and steps > UNITS[entity['item']]['range']:
            raise ValidationError('The target plot is outside a selected weapon’s range.')
        furthest = max(furthest, steps)
        weapons.append(
            {
                'id': entity['id'],
                'item': entity['item'],
                'plot_id': plot['id'],
                'damage': UNITS[entity['item']]['damage'],
            }
        )
        for item, amount in RECIPES[entity['item']]['inputs'].items():
            ammunition[item] = ammunition.get(item, 0) + math.ceil(amount / 2)
    lands_at = now + timedelta(seconds=furthest * combat.TRAVEL_SECONDS_PER_PLOT)
    if lands_at > tournament.ends_at:
        raise ValidationError('This attack would land after the tournament ends.')
    result = {
        'target_id': target_id,
        'target_plot_id': target_plot['id'],
        'target_tribe_id': target_plot['tribe_id'],
        'target_item': target['item'],
        'distance': furthest,
        'lands_at': lands_at.isoformat(),
        'ammunition': ammunition,
        **combat.forecast(sum(w['damage'] for w in weapons), target, target_row.buildings, weapons=weapons),
    }
    return result, weapons


def _launch_attack(tournament, tribe, user, data, now):
    preview, weapons = _attack_selection(tournament, tribe, user, data, now)
    attack = {
        'id': _id(tournament.state),
        'attacker_id': tribe['id'],
        'user_id': user.pk,
        **{
            key: preview[key]
            for key in (
                'target_id',
                'target_plot_id',
                'target_tribe_id',
                'target_item',
                'distance',
                'lands_at',
                'ammunition',
                'sent',
            )
        },
        'launched_at': now.isoformat(),
        'status': 'in_flight',
        'weapons': weapons,
        'result': None,
    }
    for weapon in weapons:
        _, _, entity = _unit(tournament, weapon['id'])
        entity['armed'] = False
    tournament.state.setdefault('attacks', []).append(attack)
    target_country = _find(tournament.state['tribes'], attack['target_tribe_id'], 'Country')
    text = (
        f'{tribe["name"]} launched {preview["sent"]} damage at {target_country["name"]}’s '
        f'{wording.target(preview["target_item"])}. It lands at {preview["lands_at"]}.'
    )
    for country_id in (tribe['id'], target_country['id']):
        _log(tournament, country_id, None, text, 'land')


def _attack_forecast(tournament, attack):
    row = _plot_row(tournament, attack['target_plot_id'])
    target = _find(row.buildings, attack['target_id'], 'Target')
    return {
        **{
            key: attack[key]
            for key in (
                'target_id',
                'target_plot_id',
                'target_tribe_id',
                'target_item',
                'distance',
                'lands_at',
                'ammunition',
            )
        },
        **combat.forecast(attack['sent'], target, row.buildings, weapons=attack['weapons']),
    }


def _public_attack(tournament, attack):
    return {
        **attack,
        'forecast': attack['result'] if attack['status'] == 'landed' else _attack_forecast(tournament, attack),
    }


def _land_attacks(tournament, until):
    arrivals = sorted(
        (
            a
            for a in tournament.state.get('attacks', [])
            if a['status'] == 'in_flight' and parse_datetime(a['lands_at']) <= until
        ),
        key=lambda a: (parse_datetime(a['lands_at']), parse_datetime(a['launched_at']), a['id']),
    )
    for attack in arrivals:
        result = _attack_forecast(tournament, attack)
        row = _plot_row(tournament, attack['target_plot_id'])
        for hit in result['defenses']:
            _find(row.buildings, hit['id'], 'Defense')['health'] = hit['remaining']
        for hit in result['targets']:
            _find(row.buildings, hit['id'], 'Target')['health'] = hit['remaining']
        attack.update(status='landed', result=result)
        attacker = _find(tournament.state['tribes'], attack['attacker_id'], 'Country')
        target = _find(tournament.state['tribes'], attack['target_tribe_id'], 'Country')
        sent = ', '.join(f'{_name(w["item"])} {w["damage"]}' for w in attack['weapons'])
        text = (
            f'{attacker["name"]} attacked {target["name"]}’s {wording.target(attack["target_item"])}: '
            f'{result["sent"]} sent ({sent}), {result["stopped"]} stopped by defenses, '
            f'{result["landed"]} landed, {result["wasted"]} wasted.'
        )
        if any(hit['item'] == CAPITAL and hit['damage'] and not hit['remaining'] for hit in result['targets']):
            text += f' {target["name"]}’s capital has fallen.'
        for country_id in (attacker['id'], target['id']):
            _log(tournament, country_id, None, text, 'land')


@transaction.atomic
def check_attack(user, data):
    """Return the authoritative preview without spending ammunition or creating an action receipt."""
    from .accounting import TribesMaintenance, processing_enabled

    if not processing_enabled():
        raise TribesMaintenance()
    if not isinstance(data, dict):
        raise ValidationError('Expected an attack object.')
    tournament = advance_tournament(_integer(data, 'tournament_id'))
    if tournament.gameplay_retired_at:
        raise NotFound('This tournament’s gameplay has been retired.')
    tribe = _tribe(tournament.state, user.pk)
    preview, _ = _attack_selection(tournament, tribe, user, data, timezone.now())
    return preview


def _movable(tournament, entity):
    if combat.pinned(tournament.state, entity['id']):
        raise ValidationError('An incoming attack pins this target until it lands.')
    if entity.get('recovery_job_id'):
        raise ValidationError('Finish or cancel this repair or ammunition job first.')


def _deployable(tournament, tribe, unit_id):
    """A finished, unlisted weapon of this country that nothing holds in place, with the plot it stands on."""
    plot, row, entity = _unit(tournament, unit_id)
    if entity['item'] in DEFENSES:
        raise ValidationError('A defense stays where it was built. It cannot be moved.')
    if plot['tribe_id'] != tribe['id'] or entity['status'] != 'ready' or entity.get('listing_id'):
        raise PermissionDenied('Choose a finished, unlisted weapon belonging to your country.')
    _movable(tournament, entity)
    return plot, row, entity


def _move_units(tournament, tribe, user, data):
    """Move several weapons onto one plot together. Only the elected leader moves weapons.

    All of them are lifted before the first is set down, so a group can shift by a tile and weapons can trade
    places. If one of them cannot stand where it is sent, none of them moves.
    """
    _leader(tribe, user.pk)
    moves = _rows(data, 'moves', BULK_LIMIT)
    ids = [_integer(move, 'unit_id') for move in moves]
    if len(set(ids)) != len(ids):
        raise ValidationError('A weapon can only be moved to one place.')
    plot = _owned_plot(tournament.state, tribe['id'], _integer(data, 'plot_id'))
    row = _plot_row(tournament, plot['id'])
    lifted = [_deployable(tournament, tribe, unit_id) for unit_id in ids]
    for _, old_row, entity in lifted:
        old_row.buildings.remove(entity)
    moved = {}
    for move, (_, old_row, entity) in zip(moves, lifted):
        x = _integer(move, 'tile_x', minimum=0, maximum=15)
        y = _integer(move, 'tile_y', minimum=0, maximum=15)
        world.validate_placement(tournament, plot, entity['item'], x, y, row)
        if old_row is not row or (entity['x'], entity['y']) != (x, y):
            moved[entity['item']] = moved.get(entity['item'], 0) + 1
        entity.update(x=x, y=y)
        entity.pop('target_id', None)
        row.buildings.append(entity)
    if moved:
        text = f'moved {wording.goods(moved)} to {wording.plot_name(plot)}.'
        _log(tournament, tribe['id'], user.pk, text, 'land')


def _deploy(tournament, tribe, user, data):
    """Only an elected leader moves finished, unlisted weapons between their country's plots."""
    _leader(tribe, user.pk)
    old_plot, old_row, entity = _deployable(tournament, tribe, _integer(data, 'unit_id'))
    if data.get('target_id') is not None:
        raise ValidationError(
            'Standing aims have been replaced by launching an attack at one weapon or production building.'
        )
    plot = _owned_plot(tournament.state, tribe['id'], _integer(data, 'plot_id', default=old_plot['id']))
    row = _plot_row(tournament, plot['id'])
    x = _integer(data, 'tile_x', minimum=0, maximum=15, default=entity['x'])
    y = _integer(data, 'tile_y', minimum=0, maximum=15, default=entity['y'])
    world.validate_placement(tournament, plot, entity['item'], x, y, row, excluding=entity['id'])
    moved = row is not old_row or (entity['x'], entity['y']) != (x, y)
    if row is not old_row:
        old_row.buildings.remove(entity)
        row.buildings.append(entity)
    entity.update(x=x, y=y)
    entity.pop('target_id', None)
    if moved:
        _log(
            tournament, tribe['id'], user.pk, f'moved {wording.a(entity["item"])} to {wording.plot_name(plot)}.', 'land'
        )


def _listing_permission(tribe, user, listing):
    if listing['account'] == 'personal':
        if listing['user_id'] != user.pk:
            raise PermissionDenied('Only the owner may cancel a personal listing.')
    elif not tribe or listing['tribe_id'] != tribe['id']:
        raise PermissionDenied('Only a current citizen of the country may cancel this listing.')
    elif listing.get('unit_id'):
        _leader(tribe, user.pk)


def _trade(tournament, tribe, user, action, data):
    state = tournament.state
    if action == 'create_listing':
        kind = _choice(data, 'kind', ('sell', 'buy'))
        # A defense never leaves the tile it was built on, so only goods and weapons are sold
        item = _choice(data, 'item', [*TRADE_ITEMS, *UNITS])
        quantity = _integer(data, 'quantity', maximum=1_000_000)
        price = _integer(data, 'price', maximum=1_000_000)
        account = _choice(data, 'account', ('personal', 'tribe'), 'personal')
        if sum(listing['user_id'] == user.pk and listing['quantity'] > 0 for listing in state['listings']) >= 50:
            raise ValidationError('You may have at most 50 open listings.')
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
        if item in UNITS:
            _leader(tribe, user.pk)
            if kind != 'sell' or account != 'tribe' or quantity != 1:
                raise ValidationError('Weapons are sold by the country, one at a time.')
            plot, _row, entity = _unit(tournament, _integer(data, 'unit_id'))
            if (
                plot['tribe_id'] != tribe['id']
                or entity['item'] != item
                or entity['status'] != 'ready'
                or entity.get('listing_id')
            ):
                raise ValidationError('Choose a finished unlisted weapon belonging to your country.')
            _movable(tournament, entity)
            # A listed weapon stays where it stands. It has no target and does not fight until it is bought or the
            # listing is cancelled.
            entity['listing_id'] = listing['id']
            entity.pop('target_id', None)
            listing['unit_id'] = entity['id']
        elif kind == 'sell':
            _items(_inventory(state, tribe, user.pk, account), item, -quantity)
        else:
            wallets = _wallets(tournament, [user.pk]) if account == 'personal' else {}
            _pay(tournament, tribe, user.pk, account, quantity * price, wallets, 'buy_order_escrow')
        state['listings'].append(listing)
        goods = wording.amount(item, quantity)
        each = f'{wording.tnb(price)}{" each" if quantity != 1 else ""}'
        if kind == 'buy':
            text = f'posted an order to buy {goods} at {each}, paid from {wording.purse(account)}.'
        elif listing.get('unit_id'):
            text = f'listed {goods} for sale at {each}.'
        else:
            text = f'listed {goods} from {wording.store(account, item)} for sale at {each}.'
        _log(tournament, tribe['id'], user.pk, text, 'market')
        return
    listing = _find(state['listings'], _integer(data, 'listing_id'), 'Listing')
    if not listing['quantity']:
        raise ValidationError('This listing has closed.')
    if action == 'cancel_listing':
        _listing_permission(tribe, user, listing)
        owner = _find(state['tribes'], listing['tribe_id'], 'Country')
        quantity = listing['quantity']
        listing['quantity'] = 0
        goods = wording.amount(listing['item'], quantity)
        if listing.get('unit_id'):
            _, _, entity = _unit(tournament, listing['unit_id'])
            entity.pop('listing_id', None)
            text = f'took {goods} off the market.'
        elif listing['kind'] == 'sell':
            _items(_inventory(state, owner, listing['user_id'], listing['account']), listing['item'], quantity)
            store = wording.store(listing['account'], listing['item'])
            text = f'took down the listing for {goods}. The goods went back to {store}.'
        else:
            escrow = f'{wording.tnb(quantity * listing["price"])} set aside for it'
            text = f'cancelled the order to buy {goods}. The {escrow} went back to {wording.purse(listing["account"])}.'
            wallets = _wallets(tournament, [listing['user_id']]) if listing['account'] == 'personal' else {}
            _credit(
                tournament,
                owner,
                listing['user_id'],
                listing['account'],
                quantity * listing['price'],
                wallets,
                'buy_order_refund',
            )
        _log(tournament, owner['id'], user.pk, text, 'market')
        return
    account = _choice(data, 'account', ('personal', 'tribe'), 'personal')
    _fill(
        tournament,
        tribe,
        user,
        listing,
        _integer(data, 'quantity', maximum=listing['quantity']),
        account,
        data,
        _fill_wallets(tournament, user, account, [listing]),
    )


def _fill_wallets(tournament, user, account, listings):
    ids = [user.pk] if account == 'personal' else []
    ids += [listing['user_id'] for listing in listings if listing['user_id'] and listing['account'] == 'personal']
    return _wallets(tournament, ids) if ids else {}


def _fill(tournament, tribe, user, listing, quantity, account, data, wallets):
    if listing['user_id'] == user.pk or (listing['account'] == 'tribe' and listing['tribe_id'] == tribe['id']):
        raise ValidationError('You cannot fill your own or your country’s listing.')
    state = tournament.state
    owner = _find(state['tribes'], listing['tribe_id'], 'Country') if listing['tribe_id'] else None
    amount = quantity * listing['price']
    if listing['kind'] == 'sell':
        if listing.get('unit_id'):
            _leader(tribe, user.pk)
            if account != 'tribe' or quantity != 1:
                raise ValidationError('Weapons must be bought for the country.')
            _old_plot, old_row, entity = _unit(tournament, listing['unit_id'])
            plot = _owned_plot(state, tribe['id'], _integer(data, 'plot_id'))
            row = _plot_row(tournament, plot['id'])
            x, y = _integer(data, 'tile_x', minimum=0, maximum=15), _integer(data, 'tile_y', minimum=0, maximum=15)
            world.validate_placement(tournament, plot, entity['item'], x, y, row)
            old_row.buildings.remove(entity)
            _movable(tournament, entity)
            entity.update(x=x, y=y)
            entity.pop('target_id', None)
            entity.pop('listing_id', None)
            row.buildings.append(entity)
        else:
            _deliver(tournament, tribe, user.pk, account, listing['item'], quantity)
        _pay(tournament, tribe, user.pk, account, amount, wallets, 'market_purchase')
        if listing['user_id'] is None:
            tournament.system_revenue += amount
        else:
            _credit(tournament, owner, listing['user_id'], listing['account'], amount, wallets, 'market_sale')
    else:
        _items(_inventory(state, tribe, user.pk, account), listing['item'], -quantity)
        _deliver(tournament, owner, listing['user_id'], listing['account'], listing['item'], quantity)
        _credit(tournament, tribe, user.pk, account, amount, wallets, 'buy_order_filled')
    listing['quantity'] -= quantity
    _record_trade(tournament, listing, quantity, filler=(user.pk, tribe['id'], account))
    # Both sides of a trade made it. Opening stock belongs to nobody, so only its buyer did.
    for trader_id in (user.pk, listing['user_id']):
        trader = state['players'].get(str(trader_id))
        if trader is not None:
            trader['traded'] = trader.get('traded', 0) + amount
    goods, price = wording.amount(listing['item'], quantity), wording.tnb(amount)
    lister = state['players'].get(str(listing['user_id']), {}).get('username', 'another player')
    shared = listing['account'] == 'tribe'
    # Who the trade was with, as the player who made it sees it. Opening stock belongs to nobody.
    party = 'the market' if owner is None else owner['name'] if shared else lister
    if listing['kind'] == 'sell':
        text = f'bought {goods}{" for the country" if account == "tribe" else ""} from {party} for {price}.'
        mirror = f'bought {goods} from {"the country" if shared else lister} for {price}.'
    else:
        text = f'sold {goods} from {wording.store(account, listing["item"])} to {party} for {price}.'
        mirror = f'sold {goods} to {"the country" if shared else lister} for {price}.'
    _log(tournament, tribe['id'], user.pk, text, 'market')
    # The country on the other side of the trade reads about it too
    if owner and owner['id'] != tribe['id']:
        _log(tournament, owner['id'], user.pk, mirror, 'market')


def _record_trade(tournament, listing, quantity, filler):
    """Add a fill to the public trade log. `filler` is the player who filled the listing: user, country and account."""
    if listing['user_id'] is None:
        lister = (None, None, 'market')
    else:
        lister = (listing['user_id'], listing['tribe_id'], listing['account'])
    (buyer, buyer_tribe_id, buyer_account), (seller, seller_tribe_id, seller_account) = (
        (filler, lister) if listing['kind'] == 'sell' else (lister, filler)
    )
    MarketTrade.objects.create(
        tournament=tournament,
        listing_id=listing['id'],
        item=listing['item'],
        quantity=quantity,
        price=listing['price'],
        total=quantity * listing['price'],
        buyer_id=buyer,
        buyer_tribe_id=buyer_tribe_id,
        buyer_account=buyer_account,
        seller_id=seller,
        seller_tribe_id=seller_tribe_id,
        seller_account=seller_account,
    )


def _fill_listings(tournament, tribe, user, data):
    orders = data.get('orders')
    if not isinstance(orders, list) or not 1 <= len(orders) <= 50 or not all(isinstance(x, dict) for x in orders):
        raise ValidationError('An order must contain 1–50 listing lines.')
    account = _choice(data, 'account', ('personal', 'tribe'), 'personal')
    lines = []
    for order in orders:
        listing = _find(tournament.state['listings'], _integer(order, 'listing_id'), 'Listing')
        if any(other['id'] == listing['id'] for other, _, _ in lines):
            raise ValidationError('A listing may appear only once per order.')
        lines.append((listing, _integer(order, 'quantity', maximum=listing['quantity']), order))
    wallets = _fill_wallets(tournament, user, account, [listing for listing, _, _ in lines])
    for listing, quantity, order in lines:
        _fill(tournament, tribe, user, listing, quantity, account, order, wallets)


def _transfer(tournament, tribe, user, data, *, check=False):
    """Move goods out of the player's pack or country storage. A check moves nothing and says whether they fit."""
    item = _choice(data, 'item', TRADE_ITEMS)
    quantity = _integer(data, 'quantity', maximum=1_000_000)
    source = _choice(data, 'source', ('personal', 'tribe'), 'personal')
    destination = _choice(data, 'destination', ('personal', 'tribe'), 'tribe')
    target = _find(tournament.state['tribes'], _integer(data, 'recipient_tribe_id', default=tribe['id']), 'Country')
    # Goods reach another player only through their country's storage or the market. A request that still names
    # another player's pack is refused rather than delivered somewhere it did not ask for.
    if destination == 'personal' and (
        target['id'] != tribe['id'] or _integer(data, 'recipient_user_id', default=user.pk) != user.pk
    ):
        raise ValidationError('You can move goods into your own pack only, not into another player’s.')
    if source == destination and target['id'] == tribe['id']:
        raise ValidationError('Choose a different storage.')
    if check:
        # The source and the receiving storage are never the same place, so taking the goods out first cannot make
        # more room for them
        _items(dict(_inventory(tournament.state, tribe, user.pk, source)), item, -quantity)
        return _room(tournament, target, user.pk, destination, item) >= quantity
    _items(_inventory(tournament.state, tribe, user.pk, source), item, -quantity)
    _deliver(tournament, target, user.pk, destination, item, quantity)
    goods, origin = wording.amount(item, quantity), wording.store(source, item)
    if target['id'] != tribe['id']:
        text = f'sent {goods} from {origin} to {target["name"]}.'
        arrival = f'sent {goods} from {tribe["name"]} to {wording.store("tribe", item)}.'
        _log(tournament, target['id'], user.pk, arrival, 'stores')
    else:
        text = f'moved {goods} from {origin} to {wording.store(destination, item)}.'
    _log(tournament, tribe['id'], user.pk, text, 'stores')
    return True


def _upgrade_pack(tournament, tribe, user, data):
    """Make the player's own pack one level bigger, paid at once in leather from their pack or from the warehouse.

    Nothing is queued: the work was making the leather. The pack is bigger the moment it is paid for. Answers what to
    tell the player.
    """
    player = _player(tournament.state, user)
    level = player.get('pack_level', 1)
    if level >= MAX_PACK_LEVEL:
        raise ValidationError(f'Your pack is at level {level}, the highest there is.')
    # A page that is a level behind, or a second press of the button, names the level it meant to buy. It never buys
    # the level after that one.
    if data.get('level') is not None and _integer(data, 'level', maximum=MAX_PACK_LEVEL) != level + 1:
        raise ValidationError(f'Your pack is already at level {level}. Nothing was paid.')
    source = _choice(data, 'source', ('personal', 'tribe'), 'personal')
    inventory = _inventory(tournament.state, tribe, user.pk, source)
    cost = pack_upgrade_cost(level)
    place = wording.store(source, list(cost), 'your')
    short = {item: amount - inventory.get(item, 0) for item, amount in cost.items() if inventory.get(item, 0) < amount}
    if short:
        raise ValidationError(
            f'Upgrading your pack to level {level + 1} takes {wording.goods(cost)}. '
            f'{place.capitalize()} is {wording.goods(short)} short.'
        )
    for item, amount in cost.items():
        _items(inventory, item, -amount, place)
    player['pack_level'] = level + 1
    holds = f'{pack_capacity(level + 1):,}'
    _log(
        tournament,
        tribe['id'],
        user.pk,
        f'upgraded their pack to level {level + 1} with {wording.goods(cost)} '
        f'from {wording.store(source, list(cost))}. '
        f'It now holds {holds}.',
        'stores',
    )
    return f'Your pack is now level {level + 1} and holds {holds}.'


def _check_asset_access(tournament, tribe, user, action, data):
    """Joining opens citizenship immediately. Shared assets need an invitation, election or leader approval."""
    member = _find(tribe['members'], user.pk, 'Member')
    if member.get('has_asset_access', True):
        return
    if action in ('cancel_job', 'move_job'):
        # Players can only cancel or move their own work, which is cancelled on a country change.
        return
    if action == 'queue_job' and (
        data.get('kind') == 'gather' or (data.get('kind') == 'craft' and data.get('source') == 'personal')
    ):
        return
    if action in ('upgrade_pack', 'transfer_items') and data.get('source', 'personal') == 'personal':
        return
    trades = ('create_listing', 'fill_listing', 'fill_listings', 'post_contract', 'deliver_contract')
    if action in trades and data.get('account', 'personal') == 'personal':
        return
    # Cancellation must use the actual owner account, never an account named by the caller.
    if action == 'cancel_listing':
        listing = _find(tournament.state['listings'], _integer(data, 'listing_id'), 'Listing')
        if listing['account'] == 'personal':
            return
    if action == 'cancel_contract':
        contract = _find(tournament.state.get('contracts', []), _integer(data, 'contract_id'), 'Job')
        if contract['account'] == 'personal':
            return
    raise PermissionDenied('Ask the elected leader for access to shared assets and payouts.')


def _active_action(tournament, tribe, user, action, data, now):
    _check_asset_access(tournament, tribe, user, action, data)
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
        moved = 'put {} into the treasury.' if action == 'treasury_deposit' else 'took {} out of the treasury.'
        _log(tournament, tribe['id'], user.pk, moved.format(wording.tnb(amount)), 'stores')
    elif action == 'queue_job':
        _queue(tournament, tribe, user, data, now)
    elif action == 'queue_builds':
        _queue_builds(tournament, tribe, user, data, now)
    elif action == 'move_job':
        _move_job(tournament, user, data, now)
    elif action == 'purchase_land':
        _settle(tournament, tribe, user, data, now)
    elif action == 'cancel_job':
        job = _find(tournament.state['jobs'], _integer(data, 'job_id'), 'Job')
        if job['user_id'] != user.pk:
            raise PermissionDenied('Only the player doing the work can cancel it.')
        _cancel(tournament, tribe, job, leaving=False)
        _pull_forward(tournament, user.pk, now)
    elif action == 'cancel_builds':
        return _cancel_builds(tournament, tribe, user, data, now)
    elif action == 'demolish_buildings':
        _demolish_buildings(tournament, tribe, user, data)
    elif action in ('collect_building', 'demolish_building', 'speed_up'):
        return _manage_building(tournament, tribe, user, action, data, now)
    elif action == 'collect_all':
        return _collect_all(tournament, tribe, user, data)
    elif action == 'collect_resource':
        return _collect_all(tournament, tribe, user, data, item=_choice(data, 'item', RESOURCES))
    elif action == 'set_order':
        return _set_order(tournament, tribe, user, data)
    elif action in ('create_listing', 'fill_listing', 'cancel_listing'):
        _trade(tournament, tribe, user, action, data)
    elif action == 'fill_listings':
        _fill_listings(tournament, tribe, user, data)
    elif action in contracts.CONTRACT_ACTIONS:
        contracts.contract_action(tournament, tribe, user, action, data, now)
    elif action == 'launch_attack':
        _launch_attack(tournament, tribe, user, data, now)
    elif action == 'deploy':
        _deploy(tournament, tribe, user, data)
    elif action == 'move_units':
        _move_units(tournament, tribe, user, data)
    elif action == 'transfer_items':
        _transfer(tournament, tribe, user, data)
    elif action == 'upgrade_pack':
        return _upgrade_pack(tournament, tribe, user, data)
    else:
        raise ValidationError('Unknown country game action.')


def _gathering(tournament, tribe, user_id, now, groups=None):
    """Compare one hour of gathering starting now, with today's tools, food and competitors.

    This is not a forecast of the viewer's queue. Their existing gathers are replaced by the hypothetical gather;
    other current consumers keep their rates until their present room runs out or their job ends. Queued work,
    future collections and food/tool changes are not predicted. All simulations use copies.
    """
    if groups is None:
        groups = _harvest_groups(tournament, now, read_only=True)
    rows = _world_rows(tournament)
    inventory = tournament.state['players'][str(user_id)]['inventory']
    room = _room(tournament, tribe, user_id, 'personal', 'timber')
    seconds = max(0, min(3600, (tournament.ends_at - now).total_seconds())) if tournament.status == 'active' else 0
    result = {}
    for plot in tournament.state['plots']:
        if plot['tribe_id'] != tribe['id']:
            continue
        resources = {}
        row = rows.get(plot['id'])
        for item, supply in world.layout(tournament, plot)[1].items():
            remaining = row.supplies.get(item, supply['capacity']) if row else supply['capacity']
            if item == 'uranium_ore':
                tracker = tournament.state['players'][str(user_id)].get('uranium_searches', {}).get(str(plot['id']), {})
                odds = uranium.odds(tracker)
                consumers = [
                    c for c in _uranium_consumers(tournament, now, read_only=True) if c['plot']['id'] == plot['id']
                ]
                resources[item] = {
                    'remaining': round(max(0, remaining), 3),
                    'renewable': False,
                    'workers': sum('job' in c for c in consumers),
                    'buildings': sum('entity' in c for c in consumers),
                    'estimated_hour_yield': odds['chance_per_hour']
                    if remaining >= 1 and room >= 1 and seconds >= uranium.seconds_to_roll(tracker)
                    else 0,
                    **odds,
                }
                continue
            others = [
                consumer
                for consumer in groups.get((plot['id'], item), {}).get('consumers', [])
                if consumer.get('job', {}).get('user_id') != user_id
            ]
            consumers = [
                {
                    'rate': other['rate'],
                    'room': other['room'],
                    'harvest': 0,
                    'ends_after': min(seconds, (parse_datetime(other['job']['end_at']) - now).total_seconds())
                    if 'job' in other
                    else seconds,
                }
                for other in others
            ]
            viewer = {'rate': _gather_rate(tribe, inventory, item), 'room': room, 'harvest': 0, 'ends_after': seconds}
            consumers.append(viewer)
            left, elapsed = remaining, 0
            for end in sorted({consumer['ends_after'] for consumer in consumers}):
                left = _share_supply(
                    left,
                    supply['capacity'],
                    supply['regrowth'] / 3600 if supply['renewable'] else 0,
                    [consumer for consumer in consumers if consumer['ends_after'] > elapsed],
                    end - elapsed,
                )
                elapsed = end
            resources[item] = {
                'remaining': round(max(0, remaining), 3),
                'renewable': supply['renewable'],
                'workers': sum('job' in other for other in others),
                'buildings': sum('entity' in other for other in others),
                'estimated_hour_yield': round(viewer['harvest'], 3),
            }
        result[plot['id']] = resources
    return result


def _recent_jobs(jobs):
    """The latest work of a country, and everything older that is still to be done.

    A wall is one job for each of its tiles, so finished work piles up fast. It never pushes out what a player is
    still waiting for.
    """
    older = [job for job in jobs[:-RECENT_JOBS] if job['status'] in ('queued', 'working')]
    return older + jobs[-RECENT_JOBS:]


def _serialize(tournament, user, request=None):
    return _with_resources(tournament, _state_snapshot(tournament, user, request))


def _with_resources(tournament, snapshot, *, map_version=None):
    """Compute terrain and production previews from the captured world, without further database reads."""
    now = snapshot.pop('captured_at')
    viewer = snapshot['viewer']
    own_id = viewer['tribe_id'] if viewer else None
    gathering = {}
    if own_id is not None:
        own = _find(snapshot['tribes'], own_id, 'Country')
        groups = _harvest_groups(tournament, now, read_only=True)
        gathering = _gathering(tournament, own, viewer['id'], now, groups)
        own['output'] = _output(tournament, own, groups)
    for plot in snapshot['plots']:
        # Terrain and geographic resource types are public, including unclaimed producer regions.
        plot['resources'] = world.resources(tournament, plot)
    if map_version is None:
        for plot in snapshot['plots']:
            if plot['id'] in gathering:
                plot['gathering'] = gathering[plot['id']]
    else:
        # Fingerprint the actual public map after releasing the lock. Even a claim, a balance
        # change to land prices, or a new generation rule must invalidate the client's copy.
        public_map = json.dumps(snapshot['plots'], separators=(',', ':')).encode()
        snapshot['map_version'] = hashlib.sha256(public_map).hexdigest()
        if map_version == snapshot['map_version']:
            del snapshot['plots']
        # Always replace the viewer's previews, including on logout or a change of country.
        snapshot['gathering'] = gathering
    # The client calibrates its countdowns at receipt. Exclude time spent computing previews.
    snapshot['server_time'] = timezone.now().isoformat()
    return snapshot


def _state_snapshot(tournament, user, request):
    """Read the world rows, balances, membership and messages while the tournament is still locked."""
    from .membership import fee_account, immigration_fee, public_elections, wallet_balances
    from .overthrow import public_overthrows, wait_until

    # Copy the records we decorate or redact, without traversing every player's history.
    state = {**tournament.state, 'tribes': copy.deepcopy(tournament.state['tribes'])}
    user_id = user.pk if user is not None and user.is_authenticated else None
    own = _tribe(state, user_id, required=False)
    own_id = own['id'] if own else None
    now = timezone.now()
    wait = wait_until(tournament, own, user_id) if own else None
    people = [m for t in state['tribes'] for m in t['members']]
    people_ids = {m['id'] for m in people}
    if user_id is not None:
        people_ids.add(user_id)
    avatars = _avatars(people_ids, request)
    # What each citizen holds in TNB is public on their profile already, so every country's roster shows it
    balances = wallet_balances(people_ids)
    # The level a citizen has reached over all their tournaments stands beside their name
    career_levels = career.levels_of([m['id'] for m in people])
    for member in people:
        member.setdefault('has_asset_access', True)
        member['avatar'] = avatars.get(member['id'])
        member['wallet_balance'] = balances[member['id']]
        member['level'] = career_levels[member['id']]
    balance = balance_for(tournament)
    for tribe in state['tribes']:
        known = research.known_recipes(tribe)
        tribe['known_recipes'] = sorted(known)
        tribe['research'] = _research_state(tournament, tribe, tribe['id'] == own_id, known, balance)
        tribe.pop('refinery_fuel_remainder', None)
        tribe['elections'] = public_elections(tribe, user_id)
        # A vote to replace the leader is the business of the country's own citizens. Nobody else is sent it.
        tribe['overthrows'] = public_overthrows(tribe, user_id) if tribe['id'] == own_id else None
        tribe['food'] = sum(tribe['inventory'].get(i, 0) for i in MEALS)
        tribe['storage'] = _storage(tournament, tribe, user_id, 'tribe') if tribe['id'] == own_id else None
        tribe['reserved'] = _reserved(tournament, tribe, user_id, 'tribe') if tribe['id'] == own_id else None
        # The capital is chosen at kickoff. Where a country's town stands is no secret: its plots show their buildings.
        tribe.setdefault('capital_id', None)
        tribe['sites'] = _sites(tournament, tribe) if tribe['id'] == own_id else None
        tribe['output'] = None
        tribe['orders'] = _orders(tournament, tribe) if tribe['id'] == own_id else None
        tribe['emblem_image'] = _media_url(tribe.get('emblem_image'), request)
        tribe.pop('food_fraction', None)
        if tribe['id'] != own_id:
            tribe['treasury'] = None
            tribe['inventory'] = None
            tribe['food'] = None
    plots = {p['id']: p.copy() for p in state['plots']}
    claim_costs = {k: v for k, v in balance['land_costs'].items() if k != 'tnb'}
    for plot in plots.values():
        plot['buildings'] = []
        plot['claim'] = None
        plot['claim_costs'] = claim_costs.copy()
        plot['price'] = balance['land_costs']['tnb']
        plot['settlement_seconds'] = balance['settlement_seconds']
    capitals = {}
    held = Counter(plot['tribe_id'] for plot in plots.values())
    for plot, row, entity in _entities(tournament):
        plots[plot['id']]['buildings'].append(entity['item'])
        # A tournament that ended before capitals had health has none to show
        if entity['item'] == CAPITAL and 'health' in entity:
            capitals[plot['tribe_id']] = {
                'plot_id': plot['id'],
                'building_id': entity['id'],
                'health': combat.health(entity),
                'max_health': combat.maximum_health(entity),
                'targeted': combat.pinned(tournament.state, entity['id']),
            }
    for tribe in state['tribes']:
        # Every country's capital is public, like the rest of what stands on its plots: where it is, how much of its
        # health is left and whether an attack is on its way to it
        tribe['capital'] = capitals.get(tribe['id'])
        tribe['territory'] = held.get(tribe['id'], 0)
    for job in state['jobs']:
        if job['kind'] == 'settle' and job['status'] in ('queued', 'working'):
            plots[job['plot_id']]['claim'] = {k: job[k] for k in ('id', 'tribe_id', 'user_id', 'start_at', 'end_at')}
    jobs = []
    country_jobs = [job for job in state['jobs'] if job['tribe_id'] == own_id]
    for original in _recent_jobs(country_jobs):
        job = original.copy()
        # Only the player who queued the work can cancel it, so only they are told what cancelling would give back
        if job['user_id'] == user_id and job['status'] in ('queued', 'working'):
            job['refund'] = _refund(job)
        for key in PRIVATE_JOB_KEYS:
            job.pop(key, None)
        if _can_finish_early(job) and job['status'] in ('queued', 'working'):
            job['speed_up_price'] = _finish_price(job, timezone.now())
        jobs.append(job)
    units = _units(tournament)
    levels = {}
    for unit in units:
        unit.update(_public_health(tournament, unit, unit['tribe_id'], levels=levels))
        unit.pop('target_id', None)
    viewer = None
    if user_id:
        player = state['players'].get(
            str(user_id), {'id': user_id, 'username': user.username, 'inventory': {}, 'production': {}}
        )
        viewer = {
            **player,
            'avatar': avatars.get(user_id),
            'tribe_id': own_id,
            'has_asset_access': bool(own) and any(m['id'] == user_id for m in asset_members(own)),
            'is_participant': tournament.participants.filter(user_id=user_id).exists(),
            'wallet_balance': balances[user_id],
            'storage': _storage(tournament, own, user_id, 'personal')
            if str(user_id) in state['players']
            else {'used': 0, 'capacity': pack_capacity()},
            'pack_level': _pack_level(state, user_id),
            'reserved': _reserved(tournament, own, user_id, 'personal'),
            # Until when a citizen whose vote to replace the leader was turned down cannot call another
            'overthrow_wait_until': wait.isoformat() if wait and wait > now else None,
        }
    applications = [
        a.copy()
        for a in state['applications']
        if a['user_id'] == user_id
        or (own_id == a['tribe_id'] and own and own['leader_id'] == user_id)
        or a.get('inviter_id') == user_id
    ]
    # Someone who is invited or applying may not be a citizen anywhere yet, so their picture travels with the request
    waiting = [a for a in applications if a['status'] == 'pending']
    for application, avatar in zip(waiting, _avatars_of([a['user_id'] for a in waiting], request)):
        application['avatar'] = avatar
        # Legacy invitation clients still read the old payer and fee fields.
        application['payer'] = fee_account(application)
        if application['kind'] == 'invitation':
            application['max_fee'] = 0
    # A leader is told whether an applicant who pays their own fee can cover it now, so a failed approval is never
    # the first they hear of it. Only the answer travels: the balance itself stays private.
    leading = bool(own) and own['leader_id'] == user_id
    paying = [
        a
        for a in waiting
        if leading and a['tribe_id'] == own_id and a['kind'] == 'application' and a['payer'] == 'personal'
    ]
    if paying:
        held = wallet_balances([a['user_id'] for a in paying])
        for application in paying:
            application['can_pay'] = held[application['user_id']] >= immigration_fee(own)
    conversations = [
        m for m in state['messages'] if own_id is not None and own_id in (m['from_tribe_id'], m['to_tribe_id'])
    ]
    messages = conversations[-200:]
    # A pinned message can be older than the latest messages, so the pinned ones travel on their own as well
    pinned = [m for m in conversations if m.get('pinned')]
    message_avatars = _avatars([m['user_id'] for m in [*messages, *pinned]], request)
    activity = _country_activity(tournament, own_id, request=request)['results'] if own else []
    game_catalog = catalog(balance)
    if not world.natural(tournament):
        # In a tournament that began before tiles were counted, a building makes the same wherever on its ground it
        # stands
        game_catalog = {**game_catalog, 'work_reach': None, 'tile_yield': None}
    return {
        'tournament': tournament_summary(
            tournament,
            request,
            player_count=tournament.participants.count(),
            is_participant=viewer['is_participant'] if viewer else False,
        ),
        'captured_at': now,
        'catalog': game_catalog,
        'viewer': viewer,
        'tribes': state['tribes'],
        'plots': list(plots.values()),
        'jobs': jobs,
        'nuclear_projects': [
            {key: job[key] for key in ('id', 'tribe_id', 'item', 'plot_id', 'start_at', 'end_at', 'status')}
            for job in tournament.state['jobs']
            if (
                job['kind'] == 'build'
                and UNITS.get(job['item'], {}).get('nuclear')
                or job['kind'] == 'craft'
                and job['item'] == 'nuclear_warhead'
            )
            and job['status'] in ('queued', 'working')
        ],
        'units': units,
        'attacks': [_public_attack(tournament, attack) for attack in state.get('attacks', [])],
        'standings': (state.get('battle') or {}).get('standings', [])
        if tournament.status == 'finished'
        else combat.standings(state),
        'listings': [listing for listing in state['listings'] if listing['quantity'] > 0],
        'contracts': contracts.public(state, request),
        'applications': applications,
        'messages': [_message_view(m, message_avatars, request) for m in messages],
        'pinned_messages': [_message_view(m, message_avatars, request) for m in pinned],
        'diplomacy_unread': unread.diplomacy_unread(tournament, user_id, own_id),
        'chat_unread': unread.chat_unread(tournament, user_id, own_id),
        'activity': activity,
        'activity_start_id': state.get('activity_start_id'),
        'battle': state['battle'],
        # Awards are revealed at the tournament deadline.
        'awards': awards.board(tournament.state, user_id) if tournament.status == 'finished' else [],
        # The reader's career: its level, what this tournament is worth to it so far, and what it added once over
        'career': career.for_state(tournament, user_id, request),
    }


def _research_state(tournament, tribe, own, known, balance):
    plot, school = next(
        ((plot, entity) for plot, _, entity in _entities(tournament, tribe['id']) if entity['item'] == 'school'),
        (None, None),
    )
    school_level = school['level'] if school and school['status'] != 'constructing' else 0
    job = next(
        (
            job
            for job in tournament.state['jobs']
            if job['tribe_id'] == tribe['id'] and job['kind'] == 'research' and job['status'] in ('queued', 'working')
        ),
        None,
    )
    requirements = {}
    for item, recipe in RECIPES.items():
        if item in known:
            continue
        missing = research.missing_prerequisites(known, recipe['inputs'])
        requirements[item] = {
            'level': recipe.get('research_level', 0),
            'ingredients_known': not missing,
            'missing_prerequisites': missing,
        }
    return {
        'school': None
        if school is None
        else {
            'id': school['id'],
            'plot_id': plot['id'],
            'level': school['level'],
            'status': school['status'],
        },
        'job': {key: value for key, value in job.items() if key not in PRIVATE_JOB_KEYS} if own and job else None,
        'available': sorted(
            item
            for item, requirement in requirements.items()
            if requirement['level'] <= school_level and requirement['ingredients_known']
        ),
        'requirements': requirements,
        'next_upgrade': research.school_upgrade(balance, school_level) if school_level else None,
    }


def _sites(tournament, tribe):
    """Where the country's one-of-a-kind buildings stand: its town buildings, and its furnace and workshop once they
    are built. Their pages open from here as well as from the map."""
    sites = {}
    for item in (*TOWN, *FACILITIES):
        plot, entity = _site(tournament, tribe, item)
        sites[item] = entity and {
            'id': entity['id'],
            'plot_id': plot['id'],
            'x': entity['x'],
            'y': entity['y'],
            'level': entity['level'],
            'status': entity['status'],
        }
    return sites


def _output(tournament, tribe, groups):
    """What waits in each of the country's production buildings to be collected, the store it is collected into, how
    much the building makes an hour right now and whether wagons bring it in.

    A building that is full has stopped producing. One on ground that is worked out makes only its share of what
    grows back.
    """
    making = {}
    for bundle in groups.values():
        supply, consumers = bundle['supply'], bundle['consumers']
        demand = sum(consumer['rate'] for consumer in consumers)
        left = bundle['row'].supplies.get(supply['resource'], supply['capacity'])
        regrowth = supply['regrowth'] / 3600 if supply['renewable'] else 0
        share = 1 if left > 1e-8 or not demand else min(1, regrowth / demand)
        for consumer in consumers:
            if 'entity' in consumer:
                making[consumer['entity']['id']] = consumer['rate'] * share * 3600
    areas = _haul_areas(tournament).get(tribe['id'], ())
    rows = []
    for plot, row, entity in _entities(tournament, tribe['id']):
        if not _feeds(entity) or entity['status'] == 'constructing':
            continue
        tiles = world.natural(tournament) and world.supply_for(tournament, plot, entity)
        rows.append(
            {
                'id': entity['id'],
                'plot_id': plot['id'],
                'item': entity['item'],
                'level': entity['level'],
                'resource': BUILDINGS[entity['item']]['resource'],
                'store': _feeds(entity),
                'stored': entity['stored'],
                'capacity': 100 * entity['level'],
                # Units an hour right now: none from a building that is full, wrecked or out of ground
                'rate': round(making.get(entity['id'], 0), 2),
                # How many tiles of its ground it works, of the tiles within its reach, where tiles are counted
                'worked': len(world.worked(tournament, plot, row).get(entity['id'], ())) if tiles else None,
                'work_area': work_area(entity['size']) if tiles else None,
                'hauled': _hauled(areas, plot, entity),
            }
        )
    return rows


def _orders(tournament, tribe):
    """The standing work of the country's furnace, workshop and plants: what each keeps making by itself."""
    return [
        {'building_id': entity['id'], 'plot_id': plot['id'], 'building': entity['item'], 'level': entity['level']}
        | _standing(tribe, entity)
        for plot, _, entity in _entities(tournament, tribe['id'])
        if entity.get('order') and entity['status'] != 'constructing'
    ]


def get_state(user=None, tournament_id=None, request=None, *, map_version=None):
    from .accounting import TribesMaintenance, processing_enabled

    with transaction.atomic():
        if not processing_enabled():
            raise TribesMaintenance()
        if tournament_id is None:
            raise ValidationError({'tournament_id': 'Select a tournament.'})
        try:
            tournament_id = int(tournament_id)
        except (ValueError, TypeError):
            raise ValidationError('Enter a valid tournament ID.')
        tournament = advance_tournament(tournament_id)
        if tournament.gameplay_retired_at:
            raise NotFound('This tournament’s gameplay has been retired; its accounting records are retained.')
        snapshot = _state_snapshot(tournament, user, request)
    return _with_resources(tournament, snapshot, map_version=map_version)


def get_plot(user, tournament_id, plot_id, request=None):
    from .accounting import TribesMaintenance, processing_enabled

    with transaction.atomic():
        if not processing_enabled():
            raise TribesMaintenance()
        tournament = advance_tournament(tournament_id)
        if tournament.gameplay_retired_at:
            raise NotFound('This tournament’s gameplay has been retired.')
        plot = _find(tournament.state['plots'], plot_id, 'Plot')
        # Capture all plots together. Hauling and production can depend on neighbouring plots.
        row = _world_rows(tournament).get(plot_id)
        now = timezone.now()
    user_id = user.pk if user is not None and user.is_authenticated else None
    tribe = _tribe(tournament.state, user_id, required=False)
    own = tribe is not None and plot['tribe_id'] == tribe['id']
    tiles, _ = world.layout(tournament, plot)
    buildings = [world.public_building(tournament, plot, e, row, own) for e in row.buildings] if row else []
    areas = _haul_areas(tournament).get(tribe['id'], ()) if own else ()
    if own and row:
        for entity, shown in zip(row.buildings, buildings):
            if _feeds(entity):
                # Whether a wagon yard's wagons bring in what the building makes
                shown['hauled'] = _hauled(areas, plot, entity)
            if entity.get('order'):
                shown['order'] = _standing(tribe, entity)
    return {
        'plot': plot,
        'tile_size': 16,
        # The ground a tile is drawn as says which resource it holds
        'tiles': [{k: v for k, v in tile.items() if k != 'resource'} for tile in tiles],
        'buildings': buildings,
        # What lies in the ground is told to the citizens of the country that holds the plot, and to nobody else
        'supplies': _supplies(tournament, plot, now) if own else None,
        # The parts of the plot the country's wagons reach, from yards on it and on the plots next to it
        'hauling': _hauling(plot, areas) if own else None,
        # How many tiles past its walls a production building works, where buildings work the tiles around them
        'work_reach': WORK_REACH if world.natural(tournament) else None,
    }


def _hauling(plot, areas):
    """The parts of a plot that wagons reach, as rectangles of its tiles."""
    west, north = plot['x'] * TILE_SIZE, plot['y'] * TILE_SIZE
    rects = []
    for area in areas:
        left, top = max(0, area[0] - west), max(0, area[1] - north)
        right, bottom = min(TILE_SIZE, area[2] - west), min(TILE_SIZE, area[3] - north)
        if right > left and bottom > top:
            rects.append({'x': left, 'y': top, 'width': right - left, 'height': bottom - top})
    return rects


def _supplies(tournament, plot, now):
    """What a plot's ground holds of each resource, how fast it comes back and what draws on it right now.

    A plot holds one amount of each resource found on it. Every gatherer on the plot and every production building
    standing on that resource's ground draws on the same amount.
    """
    row = _world_rows(tournament).get(plot['id'])
    groups = _harvest_groups(tournament, now, read_only=True)
    supplies = []
    for resource, supply in world.layout(tournament, plot)[1].items():
        consumers = groups.get((plot['id'], resource), {}).get('consumers', [])
        remaining = max(0, row.supplies.get(resource, supply['capacity']) if row else supply['capacity'])
        regrowth = supply['regrowth'] if supply['renewable'] else 0
        demand = sum(consumer['rate'] for consumer in consumers) * 3600
        if resource == 'uranium_ore':
            consumers = [
                c for c in _uranium_consumers(tournament, now, read_only=True) if c['plot']['id'] == plot['id']
            ]
            demand = sum(uranium.odds(c['tracker'], level=c['level'])['chance_per_hour'] for c in consumers)
        supplies.append(
            {
                'resource': resource,
                **(uranium.odds({}) if resource == 'uranium_ore' else {}),
                'remaining': round(remaining, 3),
                # What the ground began with, which is also the most it can hold
                'capacity': supply['capacity'],
                'renewable': supply['renewable'],
                # Units an hour that each tile gives a level-one building that works it, where tiles are counted
                'tile_yield': round(TILE_YIELD * supply['richness'], 3) if world.natural(tournament) else None,
                # Units an hour. A supply that is full does not grow, and a fixed one never does.
                'regrowth': round(regrowth, 2),
                # Units an hour taken out right now. An empty supply gives up only what grows back.
                'draw': round(demand if remaining > 1e-8 else min(demand, regrowth), 2),
                'gatherers': sorted(consumer['job']['user_id'] for consumer in consumers if 'job' in consumer),
                'buildings': sum('entity' in consumer for consumer in consumers),
            }
        )
    return supplies


def _execute_action(tournament, tribe, user, action, data, now, request=None):
    from .membership import membership_action
    from .overthrow import overthrow_action

    if membership_action(tournament, tribe, user, action, data, now):
        return
    if overthrow_action(tournament, tribe, user, action, data, now):
        return
    if tribe is None:
        if action == 'cancel_listing':
            _trade(tournament, tribe, user, action, data)
            return
        # A player's own job stays theirs when they leave their country, as their listings do
        if action == 'cancel_contract':
            contracts.contract_action(tournament, tribe, user, action, data, now)
            return
        raise PermissionDenied('Join a country before starting work or trades.')
    if action == 'message':
        target = _find(tournament.state['tribes'], _integer(data, 'to_tribe_id', default=tribe['id']), 'Country')
        images = _message_images(tournament, user, data)
        # A message has words, pictures or both
        text = _text(data, 'text', 2000, required=not images)
        recent = [
            m for m in tournament.state['messages'] if m['user_id'] == user.pk and m['to_tribe_id'] == target['id']
        ]
        if recent and (now - parse_datetime(recent[-1]['created_at'])).total_seconds() < 2:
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
        if images:
            message['images'] = [
                {'id': row.pk, 'image': row.image.name, 'width': row.width, 'height': row.height} for row in images
            ]
            MessageImage.objects.filter(pk__in=[row.pk for row in images]).update(message_id=message['id'])
        tournament.state['messages'].append(message)
        _tag(tournament, message, user, request)
        unread.announce(tournament, message, now, request)
        sent = 'wrote in the country chat.' if target['id'] == tribe['id'] else f'sent a letter to {target["name"]}.'
        _log(tournament, tribe['id'], user.pk, sent)
    elif action in ('edit_message', 'delete_message', 'react_message', 'pin_message', 'unpin_message'):
        _change_message(tournament, tribe, user, action, data, now, request)
    else:
        if tournament.status != 'active':
            raise ValidationError('Production, trading and treasury access open at kickoff.')
        notice = _active_action(tournament, tribe, user, action, data, now)
        # Goods that were just bought, sold to a buy order or taken out of a store may have filled a gatherer's pack
        _stop_full_gathers(tournament, now)
        # What was just done may have made room for the wagons' loads, or brought in the material a furnace waited for
        _haul(tournament)
        _work_orders(tournament, 0)
        return notice


def perform_action(user, data, request=None):
    try:
        return _perform_action(user, data, request)
    except APIException as exc:
        safely_record(record_rejection, user, data, exc)
        raise


def _perform_action(user, data, request=None):
    from .accounting import assert_writes_enabled

    if not isinstance(data, dict):
        raise ValidationError('Expected an action object.')
    tournament_id = _integer(data, 'tournament_id')
    try:
        request_id = UUID(str(data.get('request_id')))
    except (ValueError, TypeError, AttributeError):
        raise ValidationError('A valid request_id UUID is required.')
    action = _text(data, 'action', 40, required=True)
    fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    advance_tournament(tournament_id)
    rejection = None
    with transaction.atomic():
        tournament = _locked_tournament(tournament_id)
        assert_writes_enabled()
        if tournament.gameplay_retired_at:
            raise NotFound('This tournament’s gameplay has been retired.')
        now = timezone.now()
        _advance(tournament, now)
        receipt = ActionReceipt.objects.filter(tournament=tournament, actor=user, request_id=request_id).first()
        if receipt:
            if receipt.fingerprint != fingerprint:
                raise RequestConflict()
            return _serialize(tournament, user, request)
        try:
            with transaction.atomic():
                if tournament.status == 'finished':
                    raise ValidationError('This tournament has ended.')
                tribe = _tribe(tournament.state, user.pk, required=False)
                watch = Watch(tournament)
                previous_jobs = {j['id'] for j in tournament.state['jobs']}
                previous_completed = {j['id'] for j in tournament.state['jobs'] if j['status'] == 'completed'}
                notice = _execute_action(tournament, tribe, user, action, data, now, request)
                _refresh_hunger(tournament)
                watch.report(now, actor=user, action=action, request=request)
                _conserve(tournament)
                _save_world(tournament)
                tournament.save()
                receipt = ActionReceipt.objects.create(
                    tournament=tournament, actor=user, request_id=request_id, fingerprint=fingerprint, action=action
                )
                queued = [j for j in tournament.state['jobs'] if j['id'] not in previous_jobs]
                safely_record(record_action, tournament, receipt, queued)
                # An action may fill a pack, start gathering with an already-full pack, or finish construction.
                # Record after the receipt establishes the new job's owner identity, in the same transaction.
                completed = [
                    j
                    for j in tournament.state['jobs']
                    if j['status'] == 'completed' and j['id'] not in previous_completed
                ]
                if completed:
                    safely_record(record_completed_work, tournament, completed)
        except APIException as exc:
            rejection = exc
        if rejection is None:
            result = _serialize(tournament, user, request)
            # What the action did, where the snapshot alone would not say: how much was collected and what stayed
            if notice:
                result['notice'] = notice
    if rejection is not None:
        raise rejection
    return result


def _reason(error):
    detail = error.detail
    while isinstance(detail, (dict, list)) and detail:
        detail = next(iter(detail.values())) if isinstance(detail, dict) else detail[0]
    return str(detail)


@transaction.atomic
def check_transfer(user, data):
    """Say whether a transfer_items action would go through now, without moving anything.

    The answer covers one amount and never how much room is left, so another country's storage stays private.
    """
    from .accounting import TribesMaintenance, processing_enabled

    if not processing_enabled():
        raise TribesMaintenance()
    if not isinstance(data, dict):
        raise ValidationError('Expected a transfer object.')
    tournament = advance_tournament(_integer(data, 'tournament_id'))
    if tournament.gameplay_retired_at:
        raise NotFound('This tournament’s gameplay has been retired.')
    try:
        if tournament.status == 'finished':
            raise ValidationError('This tournament has ended.')
        tribe = _tribe(tournament.state, user.pk, required=False)
        if tribe is None:
            raise PermissionDenied('Join a country before starting work or trades.')
        if tournament.status != 'active':
            raise ValidationError('Production, trading and treasury access open at kickoff.')
        _check_asset_access(tournament, tribe, user, 'transfer_items', data)
        fits = _transfer(tournament, tribe, user, data, check=True)
    except APIException as error:
        return {'ok': False, 'full': False, 'detail': _reason(error)}
    return {'ok': fits, 'full': not fits, 'detail': None if fits else NO_ROOM}


@transaction.atomic
def check_removal(user, data):
    """Say what a remove_member action would change now, without changing anything.

    Only the leader who could remove that member gets an answer, so it shows nothing they could not act on.
    """
    from .accounting import TribesMaintenance, processing_enabled
    from .membership import removable_member

    if not processing_enabled():
        raise TribesMaintenance()
    if not isinstance(data, dict):
        raise ValidationError('Expected a removal object.')
    tournament = advance_tournament(_integer(data, 'tournament_id'))
    if tournament.gameplay_retired_at:
        raise NotFound('This tournament’s gameplay has been retired.')
    try:
        if tournament.status == 'finished':
            raise ValidationError('This tournament has ended.')
        tribe = _tribe(tournament.state, user.pk, required=False)
        member = removable_member(tribe, user, data, timezone.now())
    except APIException as error:
        return {'ok': False, 'detail': _reason(error)}
    return {'ok': True, 'detail': None, **_removal_preview(tournament, tribe, member)}


def set_emblem(user, tournament_id, image, request=None):
    from .accounting import assert_writes_enabled

    valid, error = validate_image_dimensions(image, EMBLEM_IMAGE_SIZE, EMBLEM_IMAGE_SIZE)
    if not valid:
        raise ValidationError({'image': [error]})
    image.seek(0)
    with transaction.atomic():
        tournament = _locked_tournament(tournament_id)
        assert_writes_enabled()
        _advance(tournament, timezone.now())
        if tournament.status == 'finished':
            raise ValidationError('This tournament has ended.')
        tribe = _tribe(tournament.state, user.pk, required=False)
        _leader(tribe, user.pk)
        old_name = tribe.get('emblem_image')
        processed = process_image(image)
        name = default_storage.save(f'images/tribes/emblems/{processed.name}', processed)
        tribe['emblem_image'] = name
        _log(tournament, tribe['id'], user.pk, 'changed the country’s emblem.')
        tournament.save(update_fields=['state'])
        if old_name and old_name != name:
            transaction.on_commit(lambda: default_storage.delete(old_name))
        return _serialize(tournament, user, request)
