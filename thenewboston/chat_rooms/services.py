"""All membership changes and message writes take the same room lock in the request transaction."""

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, Exists, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from thenewboston.direct_messages.consumers import DirectMessageConsumer
from thenewboston.direct_messages.models import DirectMessageBlock
from thenewboston.social.models import Post

from .models import Membership, Room, RoomMessage
from .serializers import GROUP_LIMIT


def visible_rooms(user):
    if not user.is_authenticated:
        return Room.objects.filter(kind=Room.Kind.CHANNEL).annotate(is_member=Value(False))

    membership = Membership.objects.filter(room=OuterRef('pk'), user=user)
    return Room.objects.annotate(is_member=Exists(membership)).filter(Q(kind=Room.Kind.CHANNEL) | Q(is_member=True))


def last_post_channel_id(user, channels):
    """A null destination means #general, which stores posts separately from room messages."""
    if not channels:
        return None

    latest = (
        RoomMessage.objects.filter(sender=user, room__kind=Room.Kind.CHANNEL)
        .order_by('-created_date', '-pk')
        .values('room_id', 'created_date')
        .first()
    )
    # Leaving the last channel should reset the default, not pick an older channel.
    if not latest or not any(channel['id'] == latest['room_id'] for channel in channels):
        return None

    if Post.objects.filter(owner=user, recipient__isnull=True, created_date__gte=latest['created_date']).exists():
        return None
    return latest['room_id']


def room_summaries(user):
    """Count members and look up the read cursor without fetching the entire roster or any message bodies."""
    members = Membership.objects.filter(room=OuterRef('pk')).values('room').annotate(total=Count('pk'))
    rooms = visible_rooms(user).annotate(member_count=Coalesce(Subquery(members.values('total')), 0))
    if not user.is_authenticated:
        return rooms.annotate(has_unread=Value(False))

    last_read = Membership.objects.filter(room=OuterRef('pk'), user=user).values('last_read_message_id')
    latest = RoomMessage.objects.filter(room=OuterRef('pk')).order_by('-pk').values('pk')[:1]
    return rooms.alias(last_read=Subquery(last_read)).annotate(
        # A channel preview has no read cursor, and an empty room has no latest message.
        has_unread=Case(When(last_read__lt=Subquery(latest), then=True), default=False),
    )


def lock_room(user, room_id, *, joining=False):
    # Check membership after acquiring the lock: an owner removing a member may have held it just before us.
    room = Room.objects.select_for_update().filter(pk=room_id).first()
    if room is None:
        raise NotFound()
    if joining:
        if room.kind != Room.Kind.CHANNEL:
            raise NotFound()
    elif not room.memberships.filter(user=user).exists():
        if room.kind == Room.Kind.GROUP:
            raise NotFound()
        raise PermissionDenied('Join this channel first.')
    return room


def notify(user_id, room, change, changed_message_id=None):
    # A hint to fetch the latest state. No content travels over a socket after a membership change.
    event = {'type': 'CHAT_ROOM_CHANGED', 'room_id': room.pk, 'kind': room.kind, 'change': change}
    if changed_message_id is not None:
        event['changed_message_id'] = changed_message_id
    transaction.on_commit(lambda: DirectMessageConsumer.stream(user_id, event), robust=True)


def room_changed(room, change='membership', *, changed_message_id=None):
    # Edits and deletions may affect an older page of history. Only those events need a message id.
    if room.kind == Room.Kind.CHANNEL:
        transaction.on_commit(
            lambda: DirectMessageConsumer.stream_channel_change(room.pk, change, changed_message_id), robust=True
        )
    else:
        for user_id in room.memberships.values_list('user_id', flat=True):
            notify(user_id, room, change, changed_message_id)


def check_group_owner(user, room):
    if room.kind != Room.Kind.GROUP or room.owner_id != user.pk:
        raise PermissionDenied('Only the group owner can manage members.')


def add_group_members(room, member_ids):
    existing = set(room.memberships.values_list('user_id', flat=True))
    if existing.intersection(member_ids) or len(set(member_ids)) != len(member_ids):
        raise ValidationError({'member_ids': 'Choose new members only.'})
    if len(existing) + len(member_ids) > GROUP_LIMIT:
        raise ValidationError({'member_ids': f'A group can have at most {GROUP_LIMIT} members.'})
    if get_user_model().objects.filter(pk__in=member_ids, is_active=True).count() != len(member_ids):
        raise ValidationError({'member_ids': 'One or more members are unavailable.'})

    # A third party must not be able to put two members who have blocked each other into a group together.
    everyone = existing.union(member_ids)
    if DirectMessageBlock.objects.filter(
        Q(blocker_id__in=member_ids, blocked_id__in=everyone) | Q(blocker_id__in=everyone, blocked_id__in=member_ids)
    ).exists():
        raise PermissionDenied('One or more members cannot be added to this group.')

    Membership.objects.bulk_create([Membership(room=room, user_id=user_id) for user_id in member_ids])


def create_room(user, *, name, kind, member_ids):
    try:
        with transaction.atomic():
            room = Room.objects.create(name=name, kind=kind, owner=user)
    except IntegrityError:
        if kind == Room.Kind.CHANNEL and Room.objects.filter(kind=kind, name__iexact=name).exists():
            raise ValidationError({'name': 'A channel with that name already exists.'})
        raise
    Membership.objects.create(user=user, room=room)
    if kind == Room.Kind.GROUP:
        add_group_members(room, member_ids)
    room_changed(room)
    return room


def join_channel(user, room):
    last_message = room.messages.order_by('-pk').values_list('pk', flat=True).first()
    _, joined = room.memberships.get_or_create(user=user, defaults={'last_read_message_id': last_message or 0})
    if joined:
        if room.owner_id is None:
            room.owner = user
            room.save(update_fields=['owner', 'modified_date'])
        room_changed(room)


def leave_room(user, room):
    room.memberships.filter(user=user).delete()
    if room.kind == Room.Kind.GROUP:
        notify(user.pk, room, 'membership')
    if room.owner_id == user.pk or room.owner_id is None:
        room.owner_id = room.memberships.order_by('pk').values_list('user_id', flat=True).first()
        if room.owner_id is None and room.kind == Room.Kind.GROUP:
            room.delete()
            return
        room.save(update_fields=['owner', 'modified_date'])
    room_changed(room)
