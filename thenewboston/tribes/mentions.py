"""Tagging people in Tribes chat.

A player is tagged by writing an @ in front of their username. Only members of the conversation can be tagged: a
teammate in tribe chat, a member of either tribe in a letter. Whoever is tagged gets a notification that leads to the
message. The notification repeats the words of the message, so it follows the message: an edit rewrites it, and
deleting the message (or editing the tag out of it) removes it.
"""

import logging
import re

from thenewboston.general.enums import NotificationType
from thenewboston.general.utils.database import apply_on_commit
from thenewboston.general.utils.text import truncate_text
from thenewboston.notifications.models import Notification

logger = logging.getLogger(__name__)

# An @ that follows a letter or a digit belongs to something else, such as an email address. The pages that show a
# message split its text by the same rule.
MENTION_PATTERN = re.compile(r'(?<!\w)@(\w+)')


def find_mentions(text, tribes):
    """The members of the conversation's tribes tagged in a text, in the order they are first tagged."""
    members = {}
    for tribe in tribes:
        for member in tribe['members']:
            members.setdefault(member['username'].lower(), member)
    found = {}
    for match in MENTION_PATTERN.finditer(text):
        member = members.get(match.group(1).lower())
        if member:
            found.setdefault(member['id'], {'id': member['id'], 'username': member['username']})
    return list(found.values())


def _notifications(tournament, message, user_ids):
    return Notification.objects.filter(
        owner_id__in=user_ids,
        payload__notification_type=NotificationType.TRIBES_MENTION.value,
        payload__tournament_id=tournament.pk,
        payload__message_id=message['id'],
    )


def _stream(notification):
    def stream():
        try:
            notification.stream()
        except Exception:
            logger.exception('Could not stream Tribes mention notification %s', notification.pk)

    apply_on_commit(stream)


def _summary(tribe):
    # A tribe can be removed while teams are still being set up; its letters stay with the tribe that got them
    return {'id': tribe['id'], 'name': tribe['name']} if tribe else {'id': None, 'name': 'a tribe that has left'}


def sync_mentions(tournament, message, author, sender, recipient, avatar=None):
    """Store who a message tags and bring their notifications in line with it.

    `sender` and `recipient` are the tribes of the conversation (the same tribe twice in tribe chat). Call it after
    the text of the message was set: on sending, on every edit, and on deletion, when the text is empty.
    """
    before = {mention['id'] for mention in message.get('mentions', [])}
    mentions = find_mentions(message['text'], [tribe for tribe in (sender, recipient) if tribe])
    message['mentions'] = mentions
    # Nobody is told that they tagged themselves
    tagged = [mention['id'] for mention in mentions if mention['id'] != author.pk]
    _notifications(tournament, message, before - set(tagged)).delete()
    if not tagged:
        return
    payload = {
        'notification_type': NotificationType.TRIBES_MENTION.value,
        'mentioner': {'id': author.pk, 'username': author.username, 'avatar': avatar},
        'tournament_id': tournament.pk,
        'tournament_title': tournament.title,
        'message_id': message['id'],
        'message_preview': truncate_text(message['text'], 280),
        'from_tribe': _summary(sender),
        'to_tribe': _summary(recipient),
    }
    kept = before & set(tagged)
    for notification in _notifications(tournament, message, kept):
        notification.payload = payload
        notification.save(update_fields=['payload', 'modified_date'])
    for user_id in tagged:
        if user_id not in kept:
            _stream(Notification.objects.create(owner_id=user_id, payload=payload))
