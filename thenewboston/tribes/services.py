"""Authoritative country tournaments. Tournament -> fund -> sorted wallet lock order.

All actions catch up production before inventory or membership can change. Tile
arrays are deterministic; only changed deposits and placements are persisted.
"""

import copy
import hashlib
import json
import logging
import math
import secrets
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

from . import wording, world
from .balance import balance_for, validate_balance_settings
from .countries import COUNTRIES, world_plots
from .images import prepare_cover_image, prepare_message_image
from .mentions import sync_mentions
from .models import (
    ActionReceipt,
    Activity,
    DiplomacyReadReceipt,
    MessageImage,
    MoneyEntry,
    Tournament,
    TournamentParticipant,
)
from .notices import Watch
from .rules import (
    BUILDINGS,
    DEFENSES,
    FOOD,
    FOOD_PER_MEMBER_DAY,
    MAX_MESSAGE_IMAGES,
    MAX_PINNED_MESSAGES,
    MEALS,
    OPENING_STOCK,
    PACK_CAPACITY,
    QUEUE_SECONDS,
    REACTIONS,
    RECIPES,
    RESOURCES,
    STARTING_FOOD_DAYS,
    TRADE_ITEMS,
    UNITS,
    catalog,
    distance,
    resolve_battle,
)

logger = logging.getLogger(__name__)
MAX_AMOUNT = 1_000_000_000
MAX_TOTAL = 9_007_199_254_740_991
EMBLEM_IMAGE_SIZE = 512
# A message that is rejected or never sent leaves its uploads behind. One player can have this many of them at a
# time; they are removed once they are this old.
MAX_UNSENT_MESSAGE_IMAGES = MAX_MESSAGE_IMAGES * 3
UNSENT_MESSAGE_IMAGE_LIFETIME = timedelta(hours=24)
NO_ROOM = 'The receiving pack, warehouse or silo has no room for these goods.'
PLACES = {'goods': {'personal': 'pack', 'tribe': 'country storage'}, 'tnb': {'personal': 'wallet', 'tribe': 'treasury'}}
# What a job keeps to itself. Players are shown the rest of it.
PRIVATE_JOB_KEYS = ('reserved', 'reserved_tnb', 'vein_id', 'fraction')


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
            'topic': row.topic,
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
def mark_messages_read(user, tournament_id, tribe_id, message_id):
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


def new_state():
    return {
        'world_seed': secrets.token_hex(32),
        'next_id': 1,
        'tribes': [],
        'players': {},
        'plots': [],
        'jobs': [],
        'listings': [],
        'messages': [],
        'applications': [],
        'armory': [],
        'battle': None,
    }


def _leader(tribe, user_id):
    if tribe is None or tribe['leader_id'] != user_id:
        raise PermissionDenied('Only the elected leader may do this.')


def _world_rows(tournament):
    if not hasattr(tournament, '_world_rows'):
        tournament._world_rows = {r.plot_id: r for r in tournament.plot_states.all()}
    return tournament._world_rows


def _plot_row(tournament, plot_id):
    rows = _world_rows(tournament)
    if plot_id not in rows:
        rows[plot_id] = world.contents(tournament, plot_id)
    return rows[plot_id]


def _save_world(tournament):
    for row in _world_rows(tournament).values():
        row.save()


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


def _capacity(tournament, tribe, account, item):
    if account == 'personal':
        return PACK_CAPACITY
    food = item in FOOD
    base = max(500, tribe.get('starting_population', 0) * 15) if food else 1000
    kind = 'silo' if food else 'warehouse'
    return base + sum(
        500 * e['level']
        for _, _, e in _entities(tournament, tribe['id'])
        if e['item'] == kind and e['status'] != 'constructing'
    )


def _reserved(tournament, tribe, user_id, account):
    """Goods set aside for queued or running work, by item. They have left the inventory but still take space."""
    reserved = {}
    for job in tournament.state['jobs']:
        owns = job['user_id'] == user_id if account == 'personal' else job['tribe_id'] == tribe['id']
        if owns and job['source'] == account and job['status'] in ('queued', 'working'):
            for key, amount in job['reserved'].items():
                if amount:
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
    return max(0, _capacity(tournament, tribe, account, item) - _used(tournament, tribe, user_id, account, item))


def _deliver(tournament, tribe, user_id, account, item, amount):
    if amount > _room(tournament, tribe, user_id, account, item):
        raise ValidationError(NO_ROOM)
    _items(_inventory(tournament.state, tribe, user_id, account), item, amount)


def _deliver_output(tournament, tribe, job, amount):
    """Finished work is never refused for lack of room. What a full warehouse or silo cannot take goes into the
    worker's own pack, and only goods that fit in neither are lost. The job keeps count of both and reports them once,
    when it ends."""
    user_id, item, destination = job['user_id'], job['item'], job['destination']
    for account in (destination, 'personal') if destination == 'tribe' else (destination,):
        fits = min(amount, _room(tournament, tribe, user_id, account, item))
        if not fits:
            continue
        _items(_inventory(tournament.state, tribe, user_id, account), item, fits)
        if account != destination:
            job['output_to_pack'] = job.get('output_to_pack', 0) + fits
        amount -= fits
    if amount:
        job['output_lost'] = job.get('output_lost', 0) + amount


def _report_overflow(tournament, tribe, job):
    """One record entry for everything a job could not put where it was sent."""
    to_pack, lost = job.get('output_to_pack', 0), job.get('output_lost', 0)
    if not to_pack and not lost:
        return
    item, store = job['item'], wording.store(job['destination'], job['item'])
    if job['destination'] == 'personal':
        text = f'lost {wording.amount(item, lost)}: {store} was full.'
    elif not lost:
        text = f'put {wording.amount(item, to_pack)} in their pack: {store} was full.'
    elif not to_pack:
        text = f'lost {wording.amount(item, lost)}: {store} and their pack were full.'
    else:
        put = f'put {wording.amount(item, to_pack)} in their pack and lost {lost:,}'
        text = f'{put}: {store} and then their pack were full.'
    _log(tournament, tribe['id'], job['user_id'], text, 'work')


def _storage(tournament, tribe, user_id, account):
    if account == 'personal':
        return {'used': _used(tournament, tribe, user_id, account, 'timber'), 'capacity': PACK_CAPACITY}
    return {
        name: {
            'used': _used(tournament, tribe, user_id, account, item),
            'capacity': _capacity(tournament, tribe, account, item),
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
    if tournament.total_deposited != tournament.total_withdrawn + tournament.system_revenue + held:
        raise RuntimeError('Tribes TNB conservation check failed.')
    from .accounting import verify_accounting

    verify_accounting(tournament)


@transaction.atomic
def create_tournament(*, title, starts_at, max_players, actor, ends_at=None, cover_image=None, balance_settings=None):
    from .accounting import assert_writes_enabled

    assert_writes_enabled()
    _require_admin(actor, 'add_tournament')
    values = _configuration(title=title, starts_at=starts_at, ends_at=ends_at, max_players=max_players)
    values['balance_settings'] = _balance_configuration({} if balance_settings is None else balance_settings)
    return Tournament.objects.create(
        **values, state=new_state(), cover_image=prepare_cover_image(cover_image) if cover_image else ''
    )


@transaction.atomic
def update_tournament(
    tournament_id, *, title, starts_at, max_players, actor, ends_at=None, cover_image=None, balance_settings=None
):
    from .accounting import assert_writes_enabled

    assert_writes_enabled()
    tournament = _editable_tournament(tournament_id, actor)
    values = _configuration(title=title, starts_at=starts_at, ends_at=ends_at, max_players=max_players)
    if tournament.participants.count() > max_players:
        raise ValidationError('Capacity cannot be below the current roster size.')
    if balance_settings is not None:
        values['balance_settings'] = _balance_configuration(balance_settings)
    if cover_image is not None:
        values['cover_image'] = prepare_cover_image(cover_image) if cover_image else ''
    old_cover = tournament.cover_image.name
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
    tournament.save()
    if old_cover and old_cover != tournament.cover_image.name:
        transaction.on_commit(lambda: _delete_cover(old_cover))
    return tournament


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
    if tournament.participants.count() >= tournament.max_players:
        raise ValidationError('This tournament is full.')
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


def _found_houses(tournament, tribe, count):
    """Stand `count` finished houses on the country's home land, together on the capital while it has room.

    A country can hold more citizens than its land has room to house. Its count of houses is not cut short by that:
    the houses that fit stand on the map.
    """
    size = world.footprint('house')
    for plot in world.founding_plots(tournament.state['plots'], tribe):
        if count <= 0:
            return
        row = _plot_row(tournament, plot['id'])
        for x, y in world.house_sites(tournament, plot, row)[:count]:
            row.buildings.append(
                {
                    'id': _id(tournament.state),
                    'item': 'house',
                    'x': x,
                    'y': y,
                    'size': size,
                    'level': 1,
                    'status': 'ready',
                    'stored': 0,
                    'target_id': None,
                    'builder_id': None,
                }
            )
            count -= 1


def _start(tournament):
    state = tournament.state
    state['plots'] = world_plots(state['tribes'])
    state['last_produced_at'] = tournament.starts_at.isoformat()
    state['next_upkeep_at'] = (tournament.starts_at + timedelta(hours=1)).isoformat()
    for tribe in state['tribes']:
        tribe['starting_population'] = len(tribe['members'])
        # One house holds one citizen, and `shelter` counts the country's houses
        tribe['shelter'] = len(tribe['members'])
        _found_houses(tournament, tribe, tribe['shelter'])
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
    for item, (per_player, price) in OPENING_STOCK.items():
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


def _share_deposit(remaining, capacity, regrowth, consumers, seconds):
    """Integrate constant-rate consumers until depletion or a building fills.

    Fractional harvest belongs to the consumer and is removed from the vein
    immediately. This makes splitting the same elapsed time across HTTP polls
    give the same allocations, including when a deposit runs dry mid-interval.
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
        remaining = max(0, min(capacity, remaining + regrowth * step - extracted))
        pending = max(0, pending - step)
    return remaining


def _produce_harvest(tournament, start, end):
    plots = {plot['id']: plot for plot in tournament.state['plots']}
    countries = {tribe['id']: tribe for tribe in tournament.state['tribes']}
    layouts = {}
    groups = {}

    def group(plot_id, vein_id):
        row = _plot_row(tournament, plot_id)
        if plot_id not in layouts:
            layouts[plot_id] = world.layout(tournament, plots[plot_id])[1]
        return groups.setdefault((plot_id, vein_id), {'row': row, 'vein': layouts[plot_id][vein_id], 'consumers': []})

    for plot, row, entity in _entities(tournament):
        resource = BUILDINGS.get(entity['item'], {}).get('resource')
        if entity['status'] == 'constructing' or not resource:
            continue
        room = 100 * entity['level'] - entity['stored'] - entity.get('fraction', 0)
        if room <= 1e-8:
            continue
        vein = world.deposit_for(tournament, plot, entity)
        hunger = 0.5 if countries[plot['tribe_id']]['hungry'] and resource not in ('wheat', 'fish') else 1
        group(plot['id'], vein['id'])['consumers'].append(
            {
                'entity': entity,
                'rate': 20 * entity['level'] * vein['richness'] * hunger / 3600,
                'room': room,
                'harvest': 0,
            }
        )
    for job in tournament.state['jobs']:
        if job['kind'] != 'gather' or job['status'] not in ('queued', 'working'):
            continue
        if not parse_datetime(job['start_at']) <= start < parse_datetime(job['end_at']):
            continue
        inventory = tournament.state['players'][str(job['user_id'])]['inventory']
        tool = 'axe' if job['item'] == 'timber' else 'pickaxe' if job['item'] in ('iron_ore', 'coal', 'stone') else None
        bonus = 2 if tool and inventory.get(tool, 0) else 1
        hunger = 0.5 if countries[job['tribe_id']]['hungry'] and job['item'] not in ('wheat', 'fish') else 1
        group(job['plot_id'], job['vein_id'])['consumers'].append(
            {
                'job': job,
                'rate': 10 * bonus * hunger / 3600,
                'room': math.inf,
                'harvest': 0,
            }
        )
    # Deposits recover even when no gathering or building currently uses them.
    for plot_id, row in list(_world_rows(tournament).items()):
        for vein_id in row.deposits:
            group(plot_id, vein_id)
    seconds = (end - start).total_seconds()
    for bundle in groups.values():
        row, vein, consumers = bundle['row'], bundle['vein'], bundle['consumers']
        row.deposits[vein['id']] = _share_deposit(
            row.deposits.get(vein['id'], vein['capacity']),
            vein['capacity'],
            vein['regrowth'] / 3600 if vein['renewable'] else 0,
            consumers,
            seconds,
        )
        for consumer in consumers:
            entry = consumer.get('entity', consumer.get('job'))
            raw = entry.get('fraction', 0) + consumer['harvest']
            amount = math.floor(raw + 1e-9)
            entry['fraction'] = max(0, raw - amount)
            if 'entity' in consumer:
                entry['stored'] += amount
            else:
                _deliver_output(tournament, countries[entry['tribe_id']], entry, amount)
                entry['completed'] += amount
                _items(tournament.state['players'][str(entry['user_id'])]['production'], entry['item'], amount)


def _complete_job(tournament, tribe, job):
    level = None
    if job['kind'] == 'settle':
        plot = _find(tournament.state['plots'], job['plot_id'], 'Plot')
        plot['tribe_id'] = tribe['id']
        tournament.system_revenue += job['reserved_tnb']
        job['reserved_tnb'] = 0
    elif job['item'] in UNITS:
        tournament.state['armory'].append(
            {
                'id': _id(tournament.state),
                'tribe_id': tribe['id'],
                'item': job['item'],
                'x': None,
                'y': None,
                'size': UNITS[job['item']]['size'],
                'level': 1,
                'status': 'ready',
                'stored': 0,
                'target_id': None,
                'builder_id': job['user_id'],
            }
        )
    elif job['kind'] in ('build', 'upgrade') or job['item'] in DEFENSES:
        row = _plot_row(tournament, job['plot_id'])
        entity = _find(row.buildings, job['building_id'], 'Building')
        if job['kind'] == 'upgrade':
            entity['level'] += 1
            level = entity['level']
        entity['status'] = 'ready'
        if job['item'] == 'house' and job['kind'] == 'build':
            tribe['shelter'] += 1
    if job['kind'] != 'gather' and not (job['kind'] == 'craft' and job['item'] in TRADE_ITEMS):
        job['completed'] = job['quantity']
        if job['kind'] != 'settle':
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
    _report_overflow(tournament, tribe, job)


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
        if job['kind'] == 'craft' and job['item'] in TRADE_ITEMS:
            produced = min(job['quantity'], int((right - begins).total_seconds() // RECIPES[job['item']]['seconds']))
            delta = produced - job['completed']
            if delta:
                for item, amount in RECIPES[job['item']]['inputs'].items():
                    job['reserved'][item] -= amount * delta
                _deliver_output(tournament, tribe, job, delta)
                job['completed'] = produced
                _items(tournament.state['players'][str(job['user_id'])]['production'], job['item'], delta)
        if end >= finishes:
            _complete_job(tournament, tribe, job)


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
        owed = tribe.get('food_fraction', 0) + len(tribe['members']) * FOOD_PER_MEMBER_DAY / 24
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
        boundaries = [until, parse_datetime(tournament.state['next_upkeep_at'])]
        for job in tournament.state['jobs']:
            if job['status'] in ('queued', 'working'):
                boundaries.extend(
                    parse_datetime(job[k]) for k in ('start_at', 'end_at') if parse_datetime(job[k]) > start
                )
                if job['kind'] == 'craft' and job['item'] in TRADE_ITEMS:
                    next_item = parse_datetime(job['start_at']) + timedelta(
                        seconds=RECIPES[job['item']]['seconds'] * (job['completed'] + 1)
                    )
                    if next_item > start:
                        boundaries.append(next_item)
        end = min(t for t in boundaries if t > start)
        _produce_harvest(tournament, start, end)
        _produce_jobs(tournament, start, end)
        _refresh_hunger(tournament)
        if end >= parse_datetime(tournament.state['next_upkeep_at']):
            _upkeep(tournament)
            tournament.state['next_upkeep_at'] = (end + timedelta(hours=1)).isoformat()
        start = end
    tournament.state['last_produced_at'] = until.isoformat()
    completed = [j for j in tournament.state['jobs'] if j['status'] == 'completed' and j['id'] not in previous]
    if completed:
        safely_record(record_completed_work, tournament, completed)


def _units(tournament):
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
        if entity['item'] in (*UNITS, *DEFENSES) and entity['status'] == 'ready' and not entity.get('listing_id')
    ] + [
        {**entity, 'plot_id': None, 'quantity': 1, 'controller_id': leaders[entity['tribe_id']]}
        for entity in tournament.state['armory']
        if not entity.get('listing_id')
    ]


def _finish(tournament):
    from .accounting import lock_revenue_fund, transfer_tournament_revenue

    lock_revenue_fund()
    state = tournament.state
    for job in state['jobs']:
        if job['status'] in ('queued', 'working'):
            _cancel(tournament, _find(state['tribes'], job['tribe_id'], 'Country'), job, leaving=False)
    state['battle'] = resolve_battle(state['tribes'], _units(tournament), state['plots'])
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
    for tribe in state['tribes']:
        members = sorted(m['id'] for m in tribe['members'])
        if not members and tribe['treasury']:
            raise RuntimeError('A country with treasury funds must retain a member for settlement.')
        if members:
            share, remainder = divmod(tribe['treasury'], len(members))
            for index, user_id in enumerate(members):
                refunds[user_id] = refunds.get(user_id, 0) + share + int(index < remainder)
        left = tribe['treasury']
        tribe['treasury'] = 0
        split = f' The {wording.tnb(left)} left in the treasury was split equally among its citizens.' if left else ''
        _log(tournament, tribe['id'], None, f'The tournament ended.{split}')
    if any(refunds.values()):
        wallets = _wallets(tournament, refunds)
        for user_id, amount in sorted(refunds.items()):
            if amount:
                _money(tournament, wallets[user_id], -amount, 'tournament_refund')
    tournament.status = 'finished'
    tournament.save()
    transfer_tournament_revenue(tournament)


def _advance(tournament, now):
    from .accounting import processing_enabled
    from .membership import advance_elections

    if not processing_enabled():
        return
    if tournament.status == 'finished' or tournament.gameplay_retired_at:
        return
    watch = Watch(tournament)
    starting = tournament.status == 'upcoming' and now >= tournament.starts_at
    if starting:
        # Joining a country needs its leader's approval, so a country without citizens at kickoff could never grow.
        tournament.state['tribes'] = [tribe for tribe in tournament.state['tribes'] if tribe['members']]
    advance_elections(tournament, min(now, tournament.ends_at))
    if starting:
        _start(tournament)
    if tournament.status == 'active':
        _produce(tournament, min(now, tournament.ends_at))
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
    return {'processed': processed, 'failed': failed}


def _expected_overflow(tournament, tribe, user_id, account, item, amount, until):
    """How much of a delivery is likely to find no room in a store. Estimates existing queued deliveries and consumed
    reservations by finish time."""
    used = _used(tournament, tribe, user_id, account, item)

    def same_bucket(candidate):
        return account == 'personal' or (candidate in FOOD) == (item in FOOD)

    for job in tournament.state['jobs']:
        if job['status'] not in ('queued', 'working'):
            continue
        begins, finishes = parse_datetime(job['start_at']), parse_datetime(job['end_at'])
        if begins >= until:
            continue
        fraction = min(1, max(0, (until - begins).total_seconds() / (finishes - begins).total_seconds()))
        output = 0
        consumption = 1 if finishes <= until else 0
        if job['kind'] == 'gather':
            output = max(0, job['expected_amount'] * fraction - job['completed'])
        elif job['kind'] == 'craft' and job['item'] in TRADE_ITEMS:
            total = min(
                job['quantity'],
                math.floor((min(until, finishes) - begins).total_seconds() / RECIPES[job['item']]['seconds']),
            )
            output = max(0, total - job['completed'])
            consumption = output / max(1, job['quantity'] - job['completed'])
        owns = job['user_id'] == user_id if account == 'personal' else job['tribe_id'] == tribe['id']
        if owns and job['destination'] == account and same_bucket(job['item']):
            used += output
        if owns and job['source'] == account:
            used -= sum(value * consumption for ingredient, value in job['reserved'].items() if same_bucket(ingredient))
    return max(0, min(amount, used + amount - _capacity(tournament, tribe, account, item)))


def _queue(tournament, tribe, user, data, now):
    kind = _choice(data, 'kind', ('gather', 'craft', 'build', 'upgrade'))
    source = _choice(data, 'source', ('personal', 'tribe'), 'tribe')
    destination = _choice(data, 'destination', ('personal', 'tribe'), 'tribe')
    item = _choice(data, 'item', RESOURCES if kind == 'gather' else RECIPES) if kind != 'upgrade' else None
    quantity = _integer(data, 'quantity', maximum=1000, default=1)
    unplaced_weapon = kind == 'craft' and item in UNITS
    plot_id = None if unplaced_weapon else _integer(data, 'plot_id')
    plot = _owned_plot(tournament.state, tribe['id'], plot_id) if plot_id else None
    row = _plot_row(tournament, plot_id) if plot_id else None
    entity = None
    if kind == 'upgrade':
        entity = _find(row.buildings, _integer(data, 'building_id'), 'Building')
        if (
            entity['item'] not in BUILDINGS
            or entity['item'] == 'house'
            or entity['status'] != 'ready'
            or entity['level'] >= 5
        ):
            raise ValidationError('Choose a finished building below level five; houses do not upgrade.')
        item = entity['item']
        quantity = 1
        seconds = 3600 * entity['level']
        inputs = {key: value * entity['level'] for key, value in RECIPES[item]['inputs'].items()}
    elif kind == 'gather':
        quantity = _integer(data, 'hours', maximum=24, default=1) * 10 if 'hours' in data else quantity
        seconds = quantity * 360
        inputs = {}
    else:
        if (kind == 'build') != (item in BUILDINGS):
            raise ValidationError('Choose build for a building and craft for goods, weapons or defenses.')
        if item in (*BUILDINGS, *UNITS, *DEFENSES) and quantity != 1:
            raise ValidationError('Place one building, weapon or defense at a time.')
        recipe = RECIPES[item]
        if recipe['facility'] and not any(
            e['item'] == recipe['facility'] and e['status'] != 'constructing'
            for _, _, e in _entities(tournament, tribe['id'])
        ):
            raise ValidationError(f'Your country needs a finished {recipe["facility"]}.')
        seconds = recipe['seconds'] * quantity
        inputs = {key: value * quantity for key, value in recipe['inputs'].items()}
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
        'plot_id': plot_id,
        'start_at': start.isoformat(),
        'end_at': end.isoformat(),
        'status': 'working' if start == now else 'queued',
        'source': source,
        'destination': destination,
        'reserved': inputs.copy(),
        'reserved_tnb': 0,
        'fraction': 0,
    }
    if kind == 'gather':
        tiles, veins = world.layout(tournament, plot)
        if 'tile_x' in data or 'tile_y' in data:
            x, y = _integer(data, 'tile_x', minimum=0, maximum=15), _integer(data, 'tile_y', minimum=0, maximum=15)
            tile = next(t for t in tiles if t['x'] == x and t['y'] == y)
            vein = veins[tile['vein_id']]
            if vein['resource'] != item:
                raise ValidationError('That tile does not contain the selected resource.')
        else:
            vein = next((v for k, v in veins.items() if not k.startswith('trace:') and v['resource'] == item), None)
            if vein is None:
                raise ValidationError('Choose a resource present on this plot.')
        job['vein_id'] = vein['id']
        carried = tournament.state['players'][str(user.pk)]['inventory']
        tool = 'axe' if item == 'timber' else 'pickaxe' if item in ('stone', 'iron_ore', 'coal') else None
        job['expected_amount'] = quantity * (2 if tool and carried.get(tool, 0) else 1)
    elif kind == 'upgrade':
        entity['status'] = 'upgrading'
        job['building_id'] = entity['id']
    elif unplaced_weapon:
        job['destination'] = None
    elif item in (*BUILDINGS, *DEFENSES):
        x, y = _integer(data, 'tile_x', minimum=0, maximum=15), _integer(data, 'tile_y', minimum=0, maximum=15)
        size = world.validate_placement(tournament, plot, item, x, y, row)
        entity = {
            'id': _id(tournament.state),
            'item': item,
            'x': x,
            'y': y,
            'size': size,
            'level': 1,
            'status': 'constructing',
            'stored': 0,
            'target_id': None,
            'builder_id': user.pk,
        }
        row.buildings.append(entity)
        job['building_id'] = entity['id']
        job['destination'] = None
    inventory = _inventory(tournament.state, tribe, user.pk, source)
    for key, value in inputs.items():
        _items(inventory, key, -value, _place(source, owner='your'))
    # storage_warning: the store this work delivers to is likely to be full for some of its output. storage_loss: some
    # of that output is likely to be lost, because the worker's pack, which takes what a full warehouse or silo cannot,
    # is likely to be full as well.
    overflow = loss = 0
    if destination and item in TRADE_ITEMS:
        expected = job.get('expected_amount', quantity)
        overflow = loss = _expected_overflow(tournament, tribe, user.pk, destination, item, expected, end)
        if overflow and destination == 'tribe':
            loss = _expected_overflow(tournament, tribe, user.pk, 'personal', item, overflow, end)
    job['storage_warning'] = overflow > 0
    job['storage_loss'] = loss > 0
    tournament.state['jobs'].append(job)
    text = f'queued {wording.job(job, plot, entity["level"] + 1 if kind == "upgrade" else None)}.'
    if job['storage_loss']:
        text += ' Some may find no room and be lost.'
    elif job['storage_warning']:
        text += f' {wording.store(destination, item).capitalize()} may be full by then, so some may go to their pack.'
    _log(tournament, tribe['id'], user.pk, text, 'work')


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


def _cancel(tournament, tribe, job, *, leaving):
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
        else:
            row.buildings.remove(entity)
    job.update(status='cancelled', reserved={}, reserved_tnb=0)
    work = wording.job(job, _plot(tournament, job.get('plot_id')))
    text = f'left the country with {work} unfinished. It was cancelled.' if leaving else f'cancelled {work}.'
    if job['kind'] == 'settle':
        text += ' What was set aside for it went back to the country.'
    elif release['returned']:
        text += f' The unused materials went back to {wording.store(job["source"], list(release["returned"]))}.'
    _log(tournament, tribe['id'], job['user_id'], text, 'land' if job['kind'] == 'settle' else 'work')
    _report_overflow(tournament, tribe, job)


def _membership_work(tournament, tribe, user_id):
    """A member's unfinished work in this country. All of it stops when they leave."""
    return [
        job
        for job in tournament.state['jobs']
        if job['user_id'] == user_id and job['tribe_id'] == tribe['id'] and job['status'] in ('queued', 'working')
    ]


def _cancel_membership_work(tournament, tribe, user_id, now):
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
        elif job['kind'] == 'upgrade':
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
            'plot_id': plot['id'],
            'start_at': start.isoformat(),
            'end_at': end.isoformat(),
            'status': 'working' if start == now else 'queued',
            'source': 'tribe',
            'destination': None,
            'reserved': inputs,
            'reserved_tnb': costs['tnb'],
            'storage_warning': False,
        }
    )
    _log(
        tournament,
        tribe['id'],
        user.pk,
        f'started a claim on {wording.plot_name(plot)}. Its cost is set aside until it is settled.',
        'land',
    )


def _finish_price(job, now):
    """What finishing building work at once costs: 1 TNB for each minute until the work is due to end.

    Work that still waits in its builder's queue is charged for that wait as well, because paying skips it. A started
    minute counts as a whole one and the least is 1 TNB.
    """
    return max(1, math.ceil((parse_datetime(job['end_at']) - now).total_seconds() / 60))


def _manage_building(tournament, tribe, user, action, data, now):
    if action == 'speed_up':
        job = _find(tournament.state['jobs'], _integer(data, 'job_id'), 'Job')
        if job['tribe_id'] != tribe['id'] or job['kind'] not in ('build', 'upgrade') or job['item'] not in BUILDINGS:
            raise ValidationError('Only building construction and upgrades can be sped up.')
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
        job['end_at'] = now.isoformat()
        _complete_job(tournament, tribe, job)
        # Any citizen may pay, but the time that is freed belongs to the builder's queue
        _pull_forward(tournament, job['user_id'], now)
        safely_record(record_completed_work, tournament, [job])
        work = wording.job(job, _plot(tournament, job.get('plot_id')))
        paid = f'{wording.tnb(price)} from {wording.purse(account)}'
        _log(tournament, tribe['id'], user.pk, f'paid {paid} to finish {work} at once.', 'work')
        return
    plot, row, entity = _building(tournament, tribe, data)
    if action == 'demolish_building':
        _leader(tribe, user.pk)
        if entity['status'] != 'ready' or entity['item'] == 'house' or entity.get('listing_id'):
            raise ValidationError('Only finished, unlisted buildings other than houses can be demolished.')
        if entity['item'] in ('warehouse', 'silo'):
            stored_item = 'wheat' if entity['item'] == 'silo' else 'timber'
            remaining_capacity = _capacity(tournament, tribe, 'tribe', stored_item) - 500 * entity['level']
            if _used(tournament, tribe, user.pk, 'tribe', stored_item) > remaining_capacity:
                raise ValidationError(
                    'Free enough room in the remaining country storage before demolishing this building.'
                )
        row.buildings.remove(entity)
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
        amount = min(entity['stored'], _room(tournament, tribe, user.pk, 'tribe', resource))
        _items(tribe['inventory'], resource, amount)
        entity['stored'] -= amount
        building = f'the {_name(entity["item"])} on {wording.plot_name(plot)}'
        store = wording.store('tribe', resource)
        if amount:
            text = f'collected {wording.amount(resource, amount)} from {building}.'
            if entity['stored']:
                text += f' The rest did not fit in {store}.'
            _log(tournament, tribe['id'], user.pk, text, 'work')
        elif entity['stored']:
            text = f'found no room in {store} for the {_name(resource)} in {building}.'
            _log(tournament, tribe['id'], user.pk, text, 'work')


def _unit(tournament, unit_id):
    armory = next((entity for entity in tournament.state['armory'] if entity['id'] == unit_id), None)
    if armory is not None:
        return None, None, armory
    result = next(
        ((p, r, e) for p, r, e in _entities(tournament) if e['id'] == unit_id and e['item'] in (*UNITS, *DEFENSES)),
        None,
    )
    if not result:
        raise NotFound('Weapon or defense not found.')
    return result


def _deploy(tournament, tribe, user, data):
    _leader(tribe, user.pk)
    old_plot, old_row, entity = _unit(tournament, _integer(data, 'unit_id'))
    owner_id = old_plot['tribe_id'] if old_plot else entity['tribe_id']
    if owner_id != tribe['id'] or entity['status'] != 'ready' or entity.get('listing_id'):
        raise PermissionDenied('Choose a finished, unlisted weapon belonging to your country.')
    plot = _owned_plot(
        tournament.state, tribe['id'], _integer(data, 'plot_id', default=old_plot['id'] if old_plot else None)
    )
    row = _plot_row(tournament, plot['id'])
    x = _integer(data, 'tile_x', minimum=0, maximum=15, default=entity['x'])
    y = _integer(data, 'tile_y', minimum=0, maximum=15, default=entity['y'])
    world.validate_placement(tournament, plot, entity['item'], x, y, row, excluding=entity['id'])
    target = data.get('target_id')
    if target is not None:
        target = _integer(data, 'target_id')
        if (
            entity['item'] not in UNITS
            or target == tribe['id']
            or not any(
                p['tribe_id'] == target and distance(plot, p) <= UNITS[entity['item']]['range']
                for p in tournament.state['plots']
            )
        ):
            raise ValidationError('The target is outside this weapon’s range in plots.')
    if row is not old_row:
        if old_row is None:
            tournament.state['armory'].remove(entity)
        else:
            old_row.buildings.remove(entity)
        row.buildings.append(entity)
    moved = row is not old_row or (entity['x'], entity['y']) != (x, y)
    retargeted = entity.get('target_id') != target
    entity.update(x=x, y=y, target_id=target, tribe_id=tribe['id'])
    if not moved and not retargeted:
        return
    item, where = entity['item'], wording.plot_name(plot)
    enemy = next((t['name'] for t in tournament.state['tribes'] if t['id'] == target), 'another country')
    if moved:
        text = f'placed {wording.a(item)} on {where}' if old_row is None else f'moved {wording.a(item)} to {where}'
        if item not in UNITS:
            text += '.'
        elif target:
            text += f', aimed at {enemy}.'
        else:
            text += '. No target yet.' if old_row is None else '. It has no target.'
    elif target:
        text = f'aimed the {_name(item)} on {where} at {enemy}.'
    else:
        text = f'took the {_name(item)} on {where} off its target.'
    _log(tournament, tribe['id'], user.pk, text, 'land')


def _listing_permission(tribe, user, listing):
    if listing['account'] == 'personal':
        if listing['user_id'] != user.pk:
            raise PermissionDenied('Only the owner may cancel a personal listing.')
    elif not tribe or listing['tribe_id'] != tribe['id']:
        raise PermissionDenied('Only a current citizen of the country may cancel this listing.')
    elif listing['item'] in (*UNITS, *DEFENSES):
        _leader(tribe, user.pk)


def _trade(tournament, tribe, user, action, data):
    state = tournament.state
    if action == 'create_listing':
        kind = _choice(data, 'kind', ('sell', 'buy'))
        item = _choice(data, 'item', [*TRADE_ITEMS, *UNITS, *DEFENSES])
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
        if item in (*UNITS, *DEFENSES):
            _leader(tribe, user.pk)
            if kind != 'sell' or account != 'tribe' or quantity != 1:
                raise ValidationError('Weapons and defenses are country sell listings, one placement at a time.')
            plot, row, entity = _unit(tournament, _integer(data, 'unit_id'))
            if (
                (plot['tribe_id'] if plot else entity['tribe_id']) != tribe['id']
                or entity['item'] != item
                or entity['status'] != 'ready'
                or entity.get('listing_id')
            ):
                raise ValidationError('Choose a finished unlisted weapon belonging to your country.')
            entity['listing_id'] = listing['id']
            entity['target_id'] = None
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
            old_plot, old_row, entity = _unit(tournament, listing['unit_id'])
            plot = _owned_plot(state, tribe['id'], _integer(data, 'plot_id'))
            row = _plot_row(tournament, plot['id'])
            x, y = _integer(data, 'tile_x', minimum=0, maximum=15), _integer(data, 'tile_y', minimum=0, maximum=15)
            world.validate_placement(tournament, plot, entity['item'], x, y, row)
            if old_row is None:
                state['armory'].remove(entity)
            else:
                old_row.buildings.remove(entity)
            entity.update(x=x, y=y, target_id=None, tribe_id=tribe['id'])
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
    recipient = _integer(data, 'recipient_user_id', default=user.pk)
    if destination == 'personal' and (
        target['id'] != tribe['id'] or not any(m['id'] == recipient for m in tribe['members'])
    ):
        raise ValidationError('Packs may belong only to you or a fellow citizen.')
    if source == destination and target['id'] == tribe['id'] and (source == 'tribe' or recipient == user.pk):
        raise ValidationError('Choose a different recipient or storage.')
    if check:
        # The source and the receiving storage are never the same place, so taking the goods out first cannot make
        # more room for them
        _items(dict(_inventory(tournament.state, tribe, user.pk, source)), item, -quantity)
        return _room(tournament, target, recipient, destination, item) >= quantity
    _items(_inventory(tournament.state, tribe, user.pk, source), item, -quantity)
    _deliver(tournament, target, recipient, destination, item, quantity)
    goods, origin = wording.amount(item, quantity), wording.store(source, item)
    if target['id'] != tribe['id']:
        text = f'sent {goods} from {origin} to {target["name"]}.'
        arrival = f'sent {goods} from {tribe["name"]} to {wording.store("tribe", item)}.'
        _log(tournament, target['id'], user.pk, arrival, 'stores')
    elif destination == 'personal' and recipient != user.pk:
        citizen = next(member['username'] for member in tribe['members'] if member['id'] == recipient)
        text = f'gave {goods} from {origin} to {citizen}.'
    else:
        text = f'moved {goods} from {origin} to {wording.store(destination, item)}.'
    _log(tournament, tribe['id'], user.pk, text, 'stores')
    return True


def _active_action(tournament, tribe, user, action, data, now):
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
    elif action in ('collect_building', 'demolish_building', 'speed_up'):
        _manage_building(tournament, tribe, user, action, data, now)
    elif action in ('create_listing', 'fill_listing', 'cancel_listing'):
        _trade(tournament, tribe, user, action, data)
    elif action == 'fill_listings':
        _fill_listings(tournament, tribe, user, data)
    elif action == 'deploy':
        _deploy(tournament, tribe, user, data)
    elif action == 'transfer_items':
        _transfer(tournament, tribe, user, data)
    else:
        raise ValidationError('Unknown country game action.')


def _serialize(tournament, user, request=None):
    from .membership import immigration_fee, public_elections, wallet_balances

    state = copy.deepcopy(tournament.state)
    user_id = user.pk if user is not None and user.is_authenticated else None
    own = _tribe(state, user_id, required=False)
    own_id = own['id'] if own else None
    people = [m for t in state['tribes'] for m in t['members']]
    avatars = _avatars([m['id'] for m in people] + [user_id], request)
    for member in people:
        member['avatar'] = avatars.get(member['id'])
    for tribe in state['tribes']:
        tribe['elections'] = public_elections(tribe, user_id)
        tribe['food'] = sum(tribe['inventory'].get(i, 0) for i in MEALS)
        tribe['storage'] = _storage(tournament, tribe, user_id, 'tribe') if tribe['id'] == own_id else None
        tribe['reserved'] = _reserved(tournament, tribe, user_id, 'tribe') if tribe['id'] == own_id else None
        tribe['emblem_image'] = _media_url(tribe.get('emblem_image'), request)
        tribe.pop('food_fraction', None)
        if tribe['id'] != own_id:
            tribe['treasury'] = None
            tribe['inventory'] = None
            tribe['food'] = None
    if own:
        # Members see the room left in each other's packs, so nobody hands goods to a full one
        for member in own['members']:
            member['pack_room'] = (
                _room(tournament, own, member['id'], 'personal', 'timber')
                if str(member['id']) in tournament.state['players']
                else PACK_CAPACITY
            )
    plots = {p['id']: p for p in state['plots']}
    for plot in plots.values():
        plot['buildings'] = []
        plot['claim'] = None
        plot['claim_costs'] = {k: v for k, v in balance_for(tournament)['land_costs'].items() if k != 'tnb'}
        plot['price'] = balance_for(tournament)['land_costs']['tnb']
        plot['settlement_seconds'] = balance_for(tournament)['settlement_seconds']
        if own_id is not None and plot['tribe_id'] == own_id:
            # Citizens choose where to gather by what their own land holds. Tile terrain is already public.
            plot['resources'] = world.resources(tournament, plot)
    for plot, row, entity in _entities(tournament):
        plots[plot['id']]['buildings'].append(entity['item'])
    for job in state['jobs']:
        if job['kind'] == 'settle' and job['status'] in ('queued', 'working'):
            plots[job['plot_id']]['claim'] = {k: job[k] for k in ('id', 'tribe_id', 'user_id', 'start_at', 'end_at')}
    jobs = []
    for job in state['jobs']:
        if job['tribe_id'] != own_id:
            continue
        for key in PRIVATE_JOB_KEYS:
            job.pop(key, None)
        if job['kind'] in ('build', 'upgrade') and job['status'] in ('queued', 'working'):
            job['speed_up_price'] = _finish_price(job, timezone.now())
        jobs.append(job)
    units = _units(tournament)
    for unit in units:
        unit['valid_target_ids'] = []
        if unit['item'] in UNITS and unit['plot_id'] is not None:
            origin = plots[unit['plot_id']]
            unit['valid_target_ids'] = sorted(
                {
                    p['tribe_id']
                    for p in plots.values()
                    if p['tribe_id'] is not None
                    and p['tribe_id'] != unit['tribe_id']
                    and distance(origin, p) <= UNITS[unit['item']]['range']
                }
            )
        if unit['tribe_id'] != own_id and tournament.status != 'finished':
            unit.pop('target_id', None)
    viewer = None
    if user_id:
        player = state['players'].get(
            str(user_id), {'id': user_id, 'username': user.username, 'inventory': {}, 'production': {}}
        )
        wallet = Wallet.objects.filter(owner_id=user_id, currency__ticker='TNB').first()
        viewer = {
            **player,
            'avatar': avatars.get(user_id),
            'tribe_id': own_id,
            'is_participant': tournament.participants.filter(user_id=user_id).exists(),
            'wallet_balance': wallet.balance if wallet else 0,
            'storage': _storage(tournament, own, user_id, 'personal')
            if str(user_id) in state['players']
            else {'used': 0, 'capacity': PACK_CAPACITY},
            'reserved': _reserved(tournament, own, user_id, 'personal'),
        }
    applications = [
        a
        for a in state['applications']
        if a['user_id'] == user_id
        or (own_id == a['tribe_id'] and own and own['leader_id'] == user_id)
        or a.get('inviter_id') == user_id
    ]
    # Someone who is invited or applying may not be a citizen anywhere yet, so their picture travels with the request
    waiting = [a for a in applications if a['status'] == 'pending']
    for application, avatar in zip(waiting, _avatars_of([a['user_id'] for a in waiting], request)):
        application['avatar'] = avatar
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
    activity = activity_page(user, tournament.pk, request=request)['results'] if own else []
    return {
        'tournament': tournament_summary(tournament, user, request),
        'server_time': timezone.now().isoformat(),
        'catalog': catalog(balance_for(tournament)),
        'viewer': viewer,
        'tribes': state['tribes'],
        'plots': list(plots.values()),
        'jobs': jobs[-500:],
        'units': units,
        'listings': [listing for listing in state['listings'] if listing['quantity'] > 0],
        'applications': applications,
        'messages': [_message_view(m, message_avatars, request) for m in messages],
        'pinned_messages': [_message_view(m, message_avatars, request) for m in pinned],
        'diplomacy_unread': diplomacy_unread(tournament, user_id, own_id),
        'activity': activity,
        'activity_start_id': state.get('activity_start_id'),
        'battle': state['battle'],
    }


@transaction.atomic
def get_state(user=None, tournament_id=None, request=None):
    from .accounting import TribesMaintenance, processing_enabled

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
    return _serialize(tournament, user, request)


@transaction.atomic
def get_plot(user, tournament_id, plot_id, request=None):
    from .accounting import TribesMaintenance, processing_enabled

    if not processing_enabled():
        raise TribesMaintenance()
    tournament = advance_tournament(tournament_id)
    if tournament.gameplay_retired_at:
        raise NotFound('This tournament’s gameplay has been retired.')
    plot = _find(tournament.state['plots'], plot_id, 'Plot')
    user_id = user.pk if user is not None and user.is_authenticated else None
    tribe = _tribe(tournament.state, user_id, required=False)
    own = tribe is not None and plot['tribe_id'] == tribe['id']
    tiles, _ = world.layout(tournament, plot)
    row = _world_rows(tournament).get(plot_id)
    return {
        'plot': plot,
        'tile_size': 16,
        'tiles': [{k: v for k, v in tile.items() if k != 'vein_id'} for tile in tiles],
        'buildings': [world.public_building(tournament, plot, e, row, own) for e in row.buildings] if row else [],
    }


def _execute_action(tournament, tribe, user, action, data, now, request=None):
    from .membership import membership_action

    if membership_action(tournament, tribe, user, action, data, now):
        return
    if tribe is None:
        if action == 'cancel_listing':
            _trade(tournament, tribe, user, action, data)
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
        sent = 'wrote in the country chat.' if target['id'] == tribe['id'] else f'sent a letter to {target["name"]}.'
        _log(tournament, tribe['id'], user.pk, sent)
    elif action in ('edit_message', 'delete_message', 'react_message', 'pin_message', 'unpin_message'):
        _change_message(tournament, tribe, user, action, data, now, request)
    else:
        if tournament.status != 'active':
            raise ValidationError('Production, trading and treasury access open at kickoff.')
        _active_action(tournament, tribe, user, action, data, now)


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
                _execute_action(tournament, tribe, user, action, data, now, request)
                _refresh_hunger(tournament)
                watch.report(now, actor=user, action=action, request=request)
                _conserve(tournament)
                _save_world(tournament)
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
