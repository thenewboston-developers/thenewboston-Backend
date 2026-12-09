"""Messages a player has not read yet, and the notification that tells them about it.

A citizen reads two kinds of conversation: their country's own chat, and the letters another country sends to theirs.
Each citizen keeps their own place in each conversation (a `DiplomacyReadReceipt`, whose `from_tribe_id` is their own
country for the country chat). What comes after that place and was written by somebody else is unread. Reading is
explicit: the page says how far the player has read, and nothing else moves their place.

Every conversation with something unread in it has one notification for the player, never one per message, so a busy
chat cannot fill the notification list. A new message rewrites that notification with what is unread now (how many
messages, who wrote them, and the latest of them), marks it unread again and brings it back to the top of the list.
Reading the conversation marks it read. Deleting the messages it was about takes it away.

A message that tags the player is told by its mention notification (see `mentions.py`), so it does not also bring
this one back. Telling players about messages never stops a message: a failure here is logged and nothing more.
"""

import logging

from django.db import transaction
from django.utils import timezone

from thenewboston.general.enums import NotificationType
from thenewboston.general.utils.database import apply_on_commit
from thenewboston.general.utils.text import truncate_text
from thenewboston.notifications.consumers import NotificationConsumer
from thenewboston.notifications.models import Notification

from .models import DiplomacyReadReceipt

logger = logging.getLogger(__name__)

# How many of the people who wrote the unread messages a notification names, the latest first
MOST_AUTHORS = 3
# How much of the latest message a notification repeats
PREVIEW_LENGTH = 280


def _lines(state, tribe_id, from_tribe_id):
    """The messages a country's citizens receive in one conversation, oldest first. Deleted ones say nothing."""
    return [
        message
        for message in state.get('messages', [])
        if message['to_tribe_id'] == tribe_id
        and message['from_tribe_id'] == from_tribe_id
        and not message.get('deleted_at')
    ]


def _unread(lines, user_id, position):
    return [message for message in lines if message['id'] > position and message['user_id'] != user_id]


def _positions(tournament, tribe_id, from_tribe_id, user_ids):
    """How far each player has read in a conversation. A player who never read any of it is at its start."""
    return dict(
        DiplomacyReadReceipt.objects.filter(
            tournament=tournament, tribe_id=tribe_id, from_tribe_id=from_tribe_id, user_id__in=list(user_ids)
        ).values_list('user_id', 'message_id')
    )


def _summary(lines, user_id, position):
    """What is waiting for a player in a conversation: the count, the newest incoming message and the first unread."""
    incoming = [message for message in lines if message['user_id'] != user_id]
    unread = _unread(incoming, user_id, position)
    return {
        'unread_count': len(unread),
        'latest_message_id': incoming[-1]['id'] if incoming else 0,
        'first_unread_id': unread[0]['id'] if unread else None,
    }


def chat_unread(tournament, user_id, tribe_id):
    """What the player has not read in their country's own chat, or None for a player without a country."""
    if tribe_id is None:
        return None
    position = _positions(tournament, tribe_id, tribe_id, [user_id]).get(user_id, 0)
    return _summary(_lines(tournament.state, tribe_id, tribe_id), user_id, position)


def diplomacy_unread(tournament, user_id, tribe_id):
    """What the player has not read in the letters each other country sent to theirs, independently of how many
    messages the state carries."""
    if tribe_id is None:
        return []
    positions = dict(
        tournament.diplomacy_reads.filter(user_id=user_id, tribe_id=tribe_id).values_list('from_tribe_id', 'message_id')
    )
    letters = {}
    for message in tournament.state['messages']:
        sender = message['from_tribe_id']
        if message['to_tribe_id'] == tribe_id and sender != tribe_id and not message.get('deleted_at'):
            letters.setdefault(sender, []).append(message)
    return [
        {'tribe_id': sender, **_summary(letters[sender], user_id, positions.get(sender, 0))}
        for sender in sorted(letters)
    ]


def start_reading(tournament, user_id, tribe_id):
    """A citizen who joins a country starts reading its chat at the latest message. Its history is there to read, but
    it is not news to them. Letters keep counting from their first, since they are what the country agreed to."""
    lines = _lines(tournament.state, tribe_id, tribe_id)
    if not lines:
        return
    receipt, created = DiplomacyReadReceipt.objects.get_or_create(
        tournament=tournament,
        user_id=user_id,
        tribe_id=tribe_id,
        from_tribe_id=tribe_id,
        defaults={'message_id': lines[-1]['id']},
    )
    if not created and receipt.message_id < lines[-1]['id']:
        receipt.message_id = lines[-1]['id']
        receipt.save(update_fields=['message_id'])


# The notification


def _country(tribe):
    return {'id': tribe['id'], 'name': tribe['name'], 'country_code': tribe['country_code']}


def sent(tournament, tribe_id, from_tribe_id=None):
    """The notifications about unread messages that the citizens of a country hold for a tournament. Narrowed to one
    conversation by the country that writes in it."""
    found = Notification.objects.filter(
        payload__notification_type=NotificationType.TRIBES_NEW_MESSAGES.value,
        payload__tournament_id=tournament.pk,
        payload__tribe__id=tribe_id,
    )
    return found if from_tribe_id is None else found.filter(payload__from_tribe__id=from_tribe_id)


def _payload(tournament, tribe, sender, unread, avatars):
    latest = unread[-1]
    authors = []
    for message in reversed(unread):
        if all(author['id'] != message['user_id'] for author in authors):
            authors.append(
                {'id': message['user_id'], 'username': message['username'], 'avatar': avatars.get(message['user_id'])}
            )
    return {
        'notification_type': NotificationType.TRIBES_NEW_MESSAGES.value,
        'tournament_id': tournament.pk,
        'tournament_title': tournament.title,
        # The reader's country, and the country that wrote: the same one for the country chat
        'tribe': _country(tribe),
        'from_tribe': _country(sender),
        'unread_count': len(unread),
        'first_unread_id': unread[0]['id'],
        'message_id': latest['id'],
        'message_preview': truncate_text(latest['text'], PREVIEW_LENGTH),
        'image_count': len(latest.get('images', [])),
        'author': authors[0],
        'authors': authors[:MOST_AUTHORS],
        'author_count': len(authors),
    }


def _stream(notification):
    def stream():
        try:
            notification.stream()
        except Exception:
            logger.exception('Could not stream Tribes message notification %s', notification.pk)

    apply_on_commit(stream)


def _stream_removal(owner_id, notification_id):
    def stream():
        try:
            NotificationConsumer.stream_removal(owner_id=owner_id, notification_id=notification_id)
        except Exception:
            logger.exception('Could not stream the removal of Tribes message notification %s', notification_id)

    apply_on_commit(stream)


def remove(notifications):
    """Take notifications away, from the pages their owners have open too."""
    removed = list(notifications.values_list('pk', 'owner_id'))
    if not removed:
        return
    Notification.objects.filter(pk__in=[pk for pk, _ in removed]).delete()
    for pk, owner_id in removed:
        _stream_removal(owner_id, pk)


class _Conversation:
    """One conversation as its readers in one country see it."""

    def __init__(self, tournament, tribe_id, from_tribe_id):
        tribes = {tribe['id']: tribe for tribe in tournament.state.get('tribes', [])}
        self.tournament = tournament
        self.tribe = tribes.get(tribe_id)
        self.sender = tribes.get(from_tribe_id)
        self.lines = _lines(tournament.state, tribe_id, from_tribe_id) if self.tribe and self.sender else []

    def readers(self):
        return [member['id'] for member in self.tribe['members']] if self.tribe else []

    def unread(self, user_ids, request=None):
        """What each player has not read yet, and the pictures of those who wrote it."""
        from .services import _avatars

        positions = _positions(self.tournament, self.tribe['id'], self.sender['id'], user_ids)
        unread = {user_id: _unread(self.lines, user_id, positions.get(user_id, 0)) for user_id in user_ids}
        avatars = _avatars({message['user_id'] for messages in unread.values() for message in messages}, request)
        return unread, avatars

    def payload(self, unread, avatars):
        return _payload(self.tournament, self.tribe, self.sender, unread, avatars)


def _quietly(work, description, *args):
    try:
        with transaction.atomic():
            work(*args)
    except Exception:
        logger.exception('Could not %s in Tribes tournament %s', description, args[0].pk)


def announce(tournament, message, now=None, request=None):
    """Tell the readers of a conversation that a message arrived in it. Call it once the message is in the state."""
    _quietly(_announce, 'announce a message', tournament, message, now or timezone.now(), request)


def _announce(tournament, message, now, request):
    conversation = _Conversation(tournament, message['to_tribe_id'], message['from_tribe_id'])
    tagged = {mention['id'] for mention in message.get('mentions', [])}
    readers = [user_id for user_id in conversation.readers() if user_id != message['user_id'] and user_id not in tagged]
    if not readers:
        return
    unread, avatars = conversation.unread(readers, request)
    told = {
        notification.owner_id: notification
        for notification in sent(tournament, conversation.tribe['id'], conversation.sender['id']).filter(
            owner_id__in=readers
        )
    }
    for user_id in readers:
        if not unread[user_id]:
            continue
        payload = conversation.payload(unread[user_id], avatars)
        notification = told.get(user_id)
        if notification is None:
            _stream(Notification.objects.create(owner_id=user_id, payload=payload))
            continue
        # The same notification is brought back as news, so the conversation keeps one place in the list
        notification.payload = payload
        notification.is_read = False
        notification.created_date = now
        notification.save(update_fields=['payload', 'is_read', 'created_date', 'modified_date'])
        _stream(notification)


def revise(tournament, message, request=None):
    """Bring the unread notifications of a conversation in line with an edited or deleted message of it."""
    _quietly(_revise, 'revise message notifications', tournament, message, request)


def _revise(tournament, message, request):
    conversation = _Conversation(tournament, message['to_tribe_id'], message['from_tribe_id'])
    if conversation.tribe is None or conversation.sender is None:
        return
    waiting = list(sent(tournament, conversation.tribe['id'], conversation.sender['id']).filter(is_read=False))
    if not waiting:
        return
    unread, avatars = conversation.unread([notification.owner_id for notification in waiting], request)
    for notification in waiting:
        _refresh(notification, unread[notification.owner_id], conversation, avatars, empty='remove')


def settle(tournament, user, tribe_id, from_tribe_id, request=None):
    """The player read a conversation up to some message. What it told them about is read now, or less of it waits."""
    _quietly(_settle, 'settle a message notification', tournament, user, tribe_id, from_tribe_id, request)


def _settle(tournament, user, tribe_id, from_tribe_id, request):
    notification = sent(tournament, tribe_id, from_tribe_id).filter(owner=user, is_read=False).first()
    if notification is None:
        return
    conversation = _Conversation(tournament, tribe_id, from_tribe_id)
    if conversation.tribe is None or conversation.sender is None:
        return
    unread, avatars = conversation.unread([user.pk], request)
    _refresh(notification, unread[user.pk], conversation, avatars, empty='read')


def _refresh(notification, unread, conversation, avatars, *, empty):
    """Rewrite a notification with what is unread now. With nothing unread, it is marked read, or removed when the
    messages it was about are gone."""
    if not unread:
        if empty == 'remove':
            remove(Notification.objects.filter(pk=notification.pk))
            return
        # It keeps saying what arrived, as a read notification does
        notification.is_read = True
        notification.save(update_fields=['is_read', 'modified_date'])
        _stream(notification)
        return
    payload = conversation.payload(unread, avatars)
    if payload == notification.payload:
        return
    notification.payload = payload
    notification.save(update_fields=['payload', 'modified_date'])
    _stream(notification)
