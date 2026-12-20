"""
Who may keep order in a room, and what they can do about it.

A channel is public, so it has people who look after it: the owner, the moderators the owner appoints, and the staff of
the site, who moderate every channel. They delete messages, mute or ban users and answer reports. Everything they do is
written down for the other moderators. A private group has its owner only, who can delete a message of any member.
"""

from datetime import timedelta
from enum import IntEnum

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from thenewboston.direct_messages.consumers import DirectMessageConsumer

from .models import Membership, MessageReport, ModerationAction, Room, RoomRestriction

# How much of a deleted message the record keeps
EXCERPT_LENGTH = 200
LOG_LENGTH = 30
# How long a user can be kept from writing or from the channel, in seconds. A ban can also last until it is lifted.
DURATIONS = {3600: '1 hour', 86400: '24 hours', 604800: '7 days'}


class Rank(IntEnum):
    MEMBER = 0
    MODERATOR = 1
    OWNER = 2
    STAFF = 3


ROLE_NAMES = {Rank.MODERATOR: 'moderator', Rank.OWNER: 'owner', Rank.STAFF: 'staff'}


def active_restrictions(room):
    return room.restrictions.filter(Q(expires_date__isnull=True) | Q(expires_date__gt=timezone.now()))


def get_restriction(room, user):
    """What keeps the user from writing in the room right now, if anything."""
    if room.kind != Room.Kind.CHANNEL or not user.is_authenticated:
        return None

    return active_restrictions(room).filter(user=user).first()


def check_can_write(room, user):
    restriction = get_restriction(room, user)

    if restriction is None:
        return
    if restriction.kind == RoomRestriction.Kind.BAN:
        raise PermissionDenied('You are banned from this channel.')
    raise PermissionDenied('You are muted in this channel.')


def get_rank(room, user):
    """How much say the user has in the room. Whoever has more of it than someone else can moderate them."""
    is_channel = room.kind == Room.Kind.CHANNEL

    # The staff of the site stays out of private groups, which it cannot read either
    if is_channel and user.is_staff:
        return Rank.STAFF
    if room.owner_id == user.pk:
        return Rank.OWNER
    if is_channel and room.memberships.filter(user=user, role=Membership.Role.MODERATOR).exists():
        return Rank.MODERATOR
    return Rank.MEMBER


def get_viewer_role(room, user, *, is_member):
    """What the user is to the room, as its pages need it: `staff`, `owner`, `moderator`, `member` or nothing."""
    if not user.is_authenticated:
        return None

    rank = get_rank(room, user)
    if rank > Rank.MEMBER:
        return ROLE_NAMES[rank]
    return 'member' if is_member else None


def require_moderator(room, user, *, minimum=Rank.MODERATOR, target=None):
    """Stops whoever is not a moderator of the channel, or has no more say in it than the user they act on."""
    if room.kind != Room.Kind.CHANNEL:
        raise NotFound()

    rank = get_rank(room, user)
    if rank < minimum:
        raise PermissionDenied(
            'Only the owner of this channel can do that.'
            if minimum > Rank.MODERATOR
            else 'Only moderators of this channel can do that.'
        )
    if target is not None and rank <= get_rank(room, target):
        raise PermissionDenied('You cannot moderate this member.')

    # Whoever was muted by someone with more say than them has no say for as long as that lasts
    check_can_write(room, user)
    return rank


def next_owner_id(room):
    """Who a room goes to when its owner is gone: the moderator who has been in it the longest, or else the member."""
    user_ids = room.memberships.order_by('pk').values_list('user_id', flat=True)
    return user_ids.filter(role=Membership.Role.MODERATOR).first() or user_ids.first()


def can_delete_message(room, user, message):
    """The sender can always delete their message. Otherwise it takes more say in the room than the sender has."""
    if message.sender_id == user.pk:
        return True

    rank = get_rank(room, user)
    return rank > Rank.MEMBER and rank > get_rank(room, message.sender) and get_restriction(room, user) is None


def record(room, moderator, kind, *, detail='', target=None):
    ModerationAction.objects.create(
        room=room, moderator=moderator, target=target, kind=kind, detail=detail[:300].strip()
    )


def record_deletion(room, moderator, message):
    """Keeps the start of a message a moderator deleted, so the other moderators can tell what it was about."""
    if room.kind != Room.Kind.CHANNEL or message.sender_id == moderator.pk:
        return

    excerpt = ' '.join(message.content.split())[:EXCERPT_LENGTH]
    image_count = message.images.count()
    if image_count:
        excerpt = f'{excerpt} [{image_count} image{"" if image_count == 1 else "s"}]'.strip()
    record(room, moderator, ModerationAction.Kind.DELETE_MESSAGE, detail=excerpt, target=message.sender)


def announce(room, *user_ids):
    """Has the open pages of the channel read its details again, and those of the users it was about their lists."""
    room_id = room.pk
    transaction.on_commit(lambda: DirectMessageConsumer.stream_channel_change(room_id, 'moderation'), robust=True)

    for user_id in user_ids:
        event = {'type': 'CHAT_ROOM_CHANGED', 'room_id': room_id, 'kind': room.kind, 'change': 'membership'}
        transaction.on_commit(
            lambda user_id=user_id, event=event: DirectMessageConsumer.stream(user_id, event), robust=True
        )


def restrict(room, moderator, target, *, kind, duration, reason):
    """
    Mutes or bans a user. A ban also takes them out of the channel. Either one ends what the user was allowed to do
    as a moderator, and replaces a restriction they already had.
    """
    require_moderator(room, moderator, target=target)
    expires_date = timezone.now() + timedelta(seconds=duration) if duration else None
    RoomRestriction.objects.update_or_create(
        room=room,
        user=target,
        defaults={'created_by': moderator, 'expires_date': expires_date, 'kind': kind, 'reason': reason},
    )

    if kind == RoomRestriction.Kind.BAN:
        room.memberships.filter(user=target).delete()

        # Only the staff outranks an owner. The channel then goes to the next in line.
        if room.owner_id == target.pk:
            room.owner_id = next_owner_id(room)
            room.save(update_fields=['owner', 'modified_date'])
    else:
        room.memberships.filter(user=target).update(role=Membership.Role.MEMBER)

    length = DURATIONS.get(duration, 'Until lifted')
    record(room, moderator, kind, detail=f'{length}. {reason}' if reason else length, target=target)
    announce(room, target.pk)


def lift_restriction(room, moderator, target):
    require_moderator(room, moderator)
    restriction = room.restrictions.filter(user=target).first()

    if restriction is None:
        raise NotFound()

    is_ban = restriction.kind == RoomRestriction.Kind.BAN
    restriction.delete()
    record(room, moderator, ModerationAction.Kind.UNBAN if is_ban else ModerationAction.Kind.UNMUTE, target=target)
    announce(room, target.pk)


def set_moderator(room, owner, target, *, is_moderator):
    require_moderator(room, owner, minimum=Rank.OWNER)
    membership = room.memberships.filter(user=target).first()

    if membership is None:
        raise ValidationError({'user_id': ['Only a member of the channel can moderate it.']})
    if room.owner_id == target.pk:
        raise ValidationError({'user_id': ['The owner of the channel moderates it already.']})
    if is_moderator and get_restriction(room, target) is not None:
        raise ValidationError({'user_id': ['Unmute this member first.']})

    role = Membership.Role.MODERATOR if is_moderator else Membership.Role.MEMBER
    if membership.role == role:
        return

    membership.role = role
    membership.save(update_fields=['role', 'modified_date'])
    kind = ModerationAction.Kind.ADD_MODERATOR if is_moderator else ModerationAction.Kind.REMOVE_MODERATOR
    record(room, owner, kind, target=target)
    announce(room, target.pk)


def report_message(room, reporter, message, *, details, reason):
    if room.kind != Room.Kind.CHANNEL:
        raise NotFound()
    if message.sender_id == reporter.pk:
        raise ValidationError({'non_field_errors': ['You wrote this message. You can delete it yourself.']})

    restriction = get_restriction(room, reporter)
    if restriction is not None and restriction.kind == RoomRestriction.Kind.BAN:
        raise PermissionDenied('You are banned from this channel.')

    # A report that was looked at already is not opened again by the same reader
    _, created = MessageReport.objects.get_or_create(
        message=message, reporter=reporter, defaults={'details': details, 'reason': reason}
    )
    if created:
        announce(room)


def dismiss_reports(room, moderator, message):
    """Leaves a reported message where it is, and takes it off the list of the moderators."""
    require_moderator(room, moderator)

    if MessageReport.objects.filter(message=message, is_open=True).update(is_open=False):
        excerpt = ' '.join(message.content.split())[:EXCERPT_LENGTH]
        record(room, moderator, ModerationAction.Kind.DISMISS_REPORTS, detail=excerpt, target=message.sender)
        announce(room)


def delete_channel(room, user):
    """Removes a channel with everything in it. Whoever has it open is told to look again, and finds it gone."""
    require_moderator(room, user, minimum=Rank.OWNER)
    room_id = room.pk
    room.delete()
    transaction.on_commit(lambda: DirectMessageConsumer.stream_channel_change(room_id, 'membership'), robust=True)


def get_open_report_count(room):
    return MessageReport.objects.filter(message__room=room, is_open=True).values('message').distinct().count()


def get_moderators(room):
    """The owner of a channel first, then its moderators in the order they joined."""
    memberships = room.memberships.filter(Q(role=Membership.Role.MODERATOR) | Q(user=room.owner_id)).select_related(
        'user'
    )
    return sorted(memberships, key=lambda membership: (membership.user_id != room.owner_id, membership.pk))
