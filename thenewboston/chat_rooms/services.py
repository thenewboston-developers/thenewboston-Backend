"""All membership changes and message writes take the same room lock in the request transaction."""

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, Exists, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from thenewboston.direct_messages.consumers import DirectMessageConsumer
from thenewboston.direct_messages.models import DirectMessageBlock
from thenewboston.social.models import Post

from .models import Membership, Room, RoomMessage, RoomMessageImage, RoomRestriction
from .moderation import check_can_write, get_restriction, next_owner_id
from .serializers import GROUP_LIMIT
from .signals import delete_file_on_commit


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


def lock_room(user, room_id, *, joining=False, moderating=False):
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
        # The staff of the site moderates every channel without joining it.
        if not (moderating and user.is_staff):
            raise PermissionDenied('Join this channel first.')
    return room


def attach_images(room, user, message, image_ids):
    """Makes the uploaded images the images of the message, in the given order. Each one is sent only once."""
    if not image_ids:
        return

    images = {
        image.pk: image
        for image in RoomMessageImage.objects.select_for_update().filter(
            pk__in=image_ids, room=room, uploader=user, message__isnull=True
        )
    }
    if len(images) != len(image_ids):
        raise ValidationError({'image_ids': ['One or more images are unavailable. Add them again.']})

    for position, image_id in enumerate(image_ids):
        images[image_id].message = message
        images[image_id].position = position

    RoomMessageImage.objects.bulk_update(images.values(), ['message', 'position'])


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


def check_channel_owner(user, room):
    if room.kind != Room.Kind.CHANNEL or room.owner_id != user.pk:
        raise PermissionDenied('Only the channel owner can edit channel details.')
    check_can_write(room, user)


def update_channel_profile(user, room_id, data):
    room = lock_room(user, room_id)
    check_channel_owner(user, room)
    if 'avatar' in data:
        delete_file_on_commit(room.avatar)
        room.avatar = data['avatar'] or ''
    if 'description' in data:
        room.description = data['description']
    room.save(update_fields=[*data, 'modified_date'])
    room_changed(room)


def create_room(user, *, name, kind, member_ids, description='', avatar=None):
    try:
        with transaction.atomic():
            room = Room.objects.create(name=name, kind=kind, owner=user, description=description)
    except IntegrityError:
        if kind == Room.Kind.CHANNEL and Room.objects.filter(kind=kind, name__iexact=name).exists():
            raise ValidationError({'name': 'A channel with that name already exists.'})
        raise
    # Wait for the unique name check before writing a file that could otherwise be orphaned.
    if avatar:
        room.avatar = avatar
        room.save(update_fields=['avatar'])
    Membership.objects.create(user=user, room=room)
    if kind == Room.Kind.GROUP:
        add_group_members(room, member_ids)
    room_changed(room)
    return room


def join_channel(user, room):
    restriction = get_restriction(room, user)
    if restriction is not None and restriction.kind == RoomRestriction.Kind.BAN:
        raise PermissionDenied('You are banned from this channel.')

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
        room.owner_id = next_owner_id(room)
        if room.owner_id is None and room.kind == Room.Kind.GROUP:
            room.delete()
            return
        room.save(update_fields=['owner', 'modified_date'])
    room_changed(room)
