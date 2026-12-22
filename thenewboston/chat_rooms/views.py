import re

from django.contrib.auth import get_user_model
from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated, IsAuthenticatedOrReadOnly
from rest_framework.response import Response
from rest_framework.views import APIView

from thenewboston.direct_messages.serializers import ConversationUserSerializer, MessagePageSerializer
from thenewboston.general.pagination import CustomPageNumberPagination

from .images import prepare_image
from .models import MessageReport, Room, RoomMessageImage
from .moderation import (
    LOG_LENGTH,
    active_restrictions,
    can_delete_message,
    check_can_write,
    delete_channel,
    dismiss_reports,
    get_moderators,
    get_open_report_count,
    get_restriction,
    get_viewer_role,
    lift_restriction,
    record_deletion,
    report_message,
    require_moderator,
    restrict,
    set_moderator,
)
from .querysets import message_read_queryset, popular_messages_queryset
from .serializers import (
    MAX_MESSAGE_IMAGES,
    AddMembersSerializer,
    ChannelProfileSerializer,
    ImageUploadSerializer,
    MarkReadSerializer,
    MessageCreateSerializer,
    MessageEditSerializer,
    PopularRoomMessageSerializer,
    ReportSerializer,
    RestrictionSerializer,
    RoomCreateSerializer,
    RoomImageSerializer,
    RoomMessageSerializer,
    RoomSerializer,
)
from .services import (
    add_group_members,
    attach_images,
    check_channel_owner,
    check_group_owner,
    create_room,
    join_channel,
    last_post_channel_id,
    leave_room,
    lock_room,
    notify,
    room_changed,
    room_summaries,
    update_channel_profile,
    visible_rooms,
)
from .throttling import (
    RoomCreationThrottle,
    RoomImageThrottle,
    RoomMembershipThrottle,
    RoomMessageThrottle,
    RoomModerationThrottle,
    RoomReportThrottle,
)

# An image is uploaded before its message is sent, so a message that is given up leaves its uploads behind. The limit
# bounds how many of those one user can pile up before the hourly cleanup takes them away.
MAX_UNSENT_IMAGES = MAX_MESSAGE_IMAGES * 3


def serialize_users(users, request):
    return ConversationUserSerializer(users, many=True, context={'request': request}).data


def serialize_restriction(restriction):
    timestamp = serializers.DateTimeField()
    return {
        'expires_date': restriction.expires_date and timestamp.to_representation(restriction.expires_date),
        'kind': restriction.kind,
        'reason': restriction.reason,
    }


def room_detail(request, room_id):
    user = request.user
    room = get_object_or_404(room_summaries(user), pk=room_id)
    data = RoomSerializer(room, context={'request': request}).data
    data['viewer_role'] = get_viewer_role(room, user, is_member=room.is_member)

    if room.kind == Room.Kind.GROUP:
        members = room.memberships.filter(room__in=visible_rooms(user)).select_related('user').order_by('pk')
        data['members'] = serialize_users([member.user for member in members], request)
        return data

    # Who looks after a channel is for everyone to see, like the channel itself
    moderators = get_moderators(room)
    data['moderators'] = [
        {**profile, 'role': 'owner' if membership.user_id == room.owner_id else 'moderator'}
        for membership, profile in zip(
            moderators, serialize_users([membership.user for membership in moderators], request), strict=True
        )
    ]
    restriction = get_restriction(room, user)
    data['restriction'] = restriction and serialize_restriction(restriction)
    is_moderator = data['viewer_role'] in ('moderator', 'owner', 'staff')
    data['open_report_count'] = get_open_report_count(room) if is_moderator else 0
    return data


class RoomView(APIView):
    permission_classes = [IsAuthenticated]

    def get_throttles(self):
        return [] if self.request.method in ('GET', 'HEAD', 'OPTIONS') else super().get_throttles()


class RoomsView(RoomView):
    parser_classes = (JSONParser, MultiPartParser)
    throttle_classes = [RoomCreationThrottle]

    def get(self, request):
        rooms = room_summaries(request.user).filter(is_member=True).order_by('name', 'pk')
        return Response({'results': RoomSerializer(rooms, many=True, context={'request': request}).data})

    def post(self, request):
        serializer = RoomCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        room = create_room(request.user, **serializer.validated_data)
        return Response(room_detail(request, room.pk), status=status.HTTP_201_CREATED)


class PostOptionsView(RoomView):
    def get(self, request):
        channels = list(
            Room.objects.filter(kind=Room.Kind.CHANNEL, memberships__user=request.user)
            .order_by('name')
            .values('id', 'name')
        )
        return Response({'channels': channels, 'last_channel_id': last_post_channel_id(request.user, channels)})


class ChannelPagination(CustomPageNumberPagination):
    max_page_size = 100


class ChannelsView(RoomView):
    permission_classes = [IsAuthenticatedOrReadOnly]

    def get(self, request):
        channels = room_summaries(request.user).filter(kind=Room.Kind.CHANNEL).order_by('name')
        if query := request.query_params.get('q', '').strip().lstrip('#'):
            channels = (
                channels.filter(name__icontains=query) if re.fullmatch('[a-zA-Z0-9-]{1,40}', query) else channels.none()
            )
        paginator = ChannelPagination()
        page = paginator.paginate_queryset(channels, request, view=self)
        return paginator.get_paginated_response(RoomSerializer(page, many=True, context={'request': request}).data)


class RoomDetailView(RoomView):
    parser_classes = (JSONParser, MultiPartParser)
    permission_classes = [IsAuthenticatedOrReadOnly]
    throttle_classes = [RoomModerationThrottle]

    def delete(self, request, room_id):
        room = lock_room(request.user, room_id, moderating=True)
        delete_channel(room, request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def get(self, request, room_id):
        return Response(room_detail(request, room_id))

    def patch(self, request, room_id):
        # Avoid holding up messages while decoding the upload. Recheck ownership under the lock before saving.
        room = get_object_or_404(Room, kind=Room.Kind.CHANNEL, pk=room_id)
        check_channel_owner(request.user, room)
        serializer = ChannelProfileSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        update_channel_profile(request.user, room_id, serializer.validated_data)
        return Response(room_detail(request, room_id))


class JoinChannelView(RoomView):
    throttle_classes = [RoomMembershipThrottle]

    def post(self, request, room_id):
        room = lock_room(request.user, room_id, joining=True)
        join_channel(request.user, room)
        return Response(room_detail(request, room.pk))


class LeaveRoomView(RoomView):
    def post(self, request, room_id):
        room = lock_room(request.user, room_id)
        leave_room(request.user, room)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AddMembersView(RoomView):
    throttle_classes = [RoomMembershipThrottle]

    def post(self, request, room_id):
        room = lock_room(request.user, room_id)
        check_group_owner(request.user, room)
        serializer = AddMembersSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        add_group_members(room, **serializer.validated_data)
        room_changed(room)
        return Response(room_detail(request, room.pk))


class RemoveMemberView(RoomView):
    def delete(self, request, room_id, user_id):
        room = lock_room(request.user, room_id)
        check_group_owner(request.user, room)
        if user_id == request.user.pk:
            raise ValidationError({'user_id': 'Use Leave group to pass on ownership.'})
        removed, _ = room.memberships.filter(user_id=user_id).delete()
        if not removed:
            raise NotFound()
        notify(user_id, room, 'membership')
        room_changed(room)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ReadRoomView(RoomView):
    def post(self, request, room_id):
        room = get_object_or_404(visible_rooms(request.user), pk=room_id)
        if not room.is_member:
            raise PermissionDenied('Join this channel first.')
        serializer = MarkReadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        latest = room.messages.order_by('-pk').values_list('pk', flat=True).first()
        target = min(serializer.validated_data['message_id'], latest or 0)
        # A stale tab cannot roll back a newer receipt. Only lock this reader's membership, not the whole channel.
        if room.memberships.filter(user=request.user, last_read_message_id__lt=target).update(
            last_read_message_id=target
        ):
            notify(request.user.pk, room, 'read')
        return Response(status=status.HTTP_204_NO_CONTENT)


class PopularRoomMessagesView(RoomView):
    permission_classes = [IsAuthenticatedOrReadOnly]

    def get(self, request, room_id):
        room = get_object_or_404(Room, pk=room_id, kind=Room.Kind.CHANNEL)
        messages = popular_messages_queryset(room, request.user)
        return Response(PopularRoomMessageSerializer(messages, many=True, context={'request': request}).data)


class RoomMessagesView(RoomView):
    permission_classes = [IsAuthenticatedOrReadOnly]
    throttle_classes = [RoomMessageThrottle]

    def get(self, request, room_id):
        visible = visible_rooms(request.user)
        room = get_object_or_404(visible, pk=room_id)
        page = MessagePageSerializer(data=request.query_params)
        page.is_valid(raise_exception=True)
        limit = page.validated_data['limit']
        # Recheck membership as part of the message query in case access was just revoked.
        messages = message_read_queryset().filter(room=room, room__in=visible).order_by('-pk')
        if before := page.validated_data.get('before'):
            messages = messages.filter(pk__lt=before)
        rows = list(messages[: limit + 1])
        return Response(
            {
                'has_more': len(rows) > limit,
                'results': RoomMessageSerializer(reversed(rows[:limit]), many=True, context={'request': request}).data,
            }
        )

    def post(self, request, room_id):
        room = lock_room(request.user, room_id)
        check_can_write(room, request.user)
        serializer = MessageCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        image_ids = data.pop('image_ids')
        # A retry waits for the room lock before looking up the previous send.
        if client_id := data.get('client_id'):
            message = room.messages.filter(sender=request.user, client_id=client_id).first()
            if message:
                return Response(RoomMessageSerializer(message, context={'request': request}).data)
        message = room.messages.create(sender=request.user, **data)
        attach_images(room, request.user, message, image_ids)
        room.memberships.filter(user=request.user).update(last_read_message_id=message.pk)
        room_changed(room, 'message')
        message = message_read_queryset().get(pk=message.pk)
        return Response(
            RoomMessageSerializer(message, context={'request': request}).data, status=status.HTTP_201_CREATED
        )


class RoomMessageView(RoomView):
    permission_classes = [IsAuthenticatedOrReadOnly]
    throttle_classes = [RoomMessageThrottle]

    def get(self, request, room_id, message_id):
        message = get_object_or_404(
            message_read_queryset().filter(room__in=visible_rooms(request.user), room_id=room_id), pk=message_id
        )
        return Response(RoomMessageSerializer(message, context={'request': request}).data)

    @staticmethod
    def own_message(request, room_id, message_id):
        room = lock_room(request.user, room_id)
        message = get_object_or_404(room.messages, pk=message_id)
        if message.sender_id != request.user.pk:
            raise PermissionDenied('Only the sender can change a message.')
        message.sender = request.user
        return room, message

    def delete(self, request, room_id, message_id):
        room = lock_room(request.user, room_id, moderating=True)
        message = get_object_or_404(room.messages.select_related('sender'), pk=message_id)
        if not can_delete_message(room, request.user, message):
            raise PermissionDenied('Only the sender or a moderator can delete a message.')
        record_deletion(room, request.user, message)
        message.delete()
        room_changed(room, 'message', changed_message_id=message_id)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def patch(self, request, room_id, message_id):
        room, message = self.own_message(request, room_id, message_id)
        check_can_write(room, request.user)
        serializer = MessageEditSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        content = serializer.validated_data['content']
        if not content and not message.images.exists():
            raise ValidationError({'content': ['This field may not be blank.']}, code='blank')
        if message.content != content:
            message.content = content
            message.edited_date = timezone.now()
            message.save(update_fields=['content', 'edited_date', 'modified_date'])
            room_changed(room, 'message', changed_message_id=message_id)
        message = message_read_queryset().get(pk=message.pk)
        return Response(RoomMessageSerializer(message, context={'request': request}).data)


class RoomImagesView(RoomView):
    """
    Upload of one image for a message that is about to be sent. The returned id is then listed in `image_ids` of the
    message. Images are uploaded one request at a time, so the size of a request does not grow with their number.
    """

    parser_classes = (MultiPartParser, FormParser)
    throttle_classes = [RoomImageThrottle]

    def post(self, request, room_id):
        user = request.user
        # Without the lock of the room, which nobody should wait for while a picture is being made smaller
        room = get_object_or_404(visible_rooms(user), pk=room_id)
        if not room.is_member:
            raise PermissionDenied('Join this channel first.')
        check_can_write(room, user)
        serializer = ImageUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        if RoomMessageImage.objects.filter(uploader=user, message__isnull=True).count() >= MAX_UNSENT_IMAGES:
            raise ValidationError({'image': ['You have too many images that were not sent. Try again later.']})

        picture, width, height = prepare_image(serializer.validated_data['image'])
        image = RoomMessageImage.objects.create(room=room, uploader=user, image=picture, width=width, height=height)
        return Response(RoomImageSerializer(image, context={'request': request}).data, status=status.HTTP_201_CREATED)


class ModerationView(RoomView):
    """Everything the moderators of a channel have to look at, in one answer: reports, restrictions and the record."""

    def get(self, request, room_id):
        room = get_object_or_404(visible_rooms(request.user).filter(kind=Room.Kind.CHANNEL), pk=room_id)
        require_moderator(room, request.user)
        timestamp = serializers.DateTimeField()
        context = {'request': request}

        open_reports = MessageReport.objects.filter(is_open=True).select_related('reporter').order_by('pk')
        reported = (
            message_read_queryset()
            .filter(room=room, reports__is_open=True)
            .distinct()
            .prefetch_related(Prefetch('reports', queryset=open_reports, to_attr='open_reports'))
            .order_by('-pk')[:LOG_LENGTH]
        )
        restrictions = active_restrictions(room).select_related('created_by', 'user').order_by('-pk')
        actions = room.moderation_actions.select_related('moderator', 'target').order_by('-pk')[:LOG_LENGTH]

        def profile(user):
            return user and ConversationUserSerializer(user, context=context).data

        return Response(
            {
                'log': [
                    {
                        'created_date': timestamp.to_representation(action.created_date),
                        'detail': action.detail,
                        'id': action.pk,
                        'kind': action.kind,
                        'moderator': profile(action.moderator),
                        'target': profile(action.target),
                    }
                    for action in actions
                ],
                'reports': [
                    {
                        'message': RoomMessageSerializer(message, context=context).data,
                        'reports': [
                            {
                                'created_date': timestamp.to_representation(report.created_date),
                                'details': report.details,
                                'reason': report.reason,
                                'reporter': profile(report.reporter),
                            }
                            for report in message.open_reports
                        ],
                    }
                    for message in reported
                ],
                'restrictions': [
                    {
                        **serialize_restriction(restriction),
                        'created_by': profile(restriction.created_by),
                        'created_date': timestamp.to_representation(restriction.created_date),
                        'user': profile(restriction.user),
                    }
                    for restriction in restrictions
                ],
            }
        )


class ModerationWriteView(RoomView):
    throttle_classes = [RoomModerationThrottle]

    @staticmethod
    def get_target(user_id):
        return get_object_or_404(get_user_model(), pk=user_id, is_active=True)


class RestrictionsView(ModerationWriteView):
    def post(self, request, room_id):
        room = lock_room(request.user, room_id, moderating=True)
        serializer = RestrictionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        target = self.get_target(data.pop('user_id'))
        restrict(room, request.user, target, **data)
        if data['kind'] == 'ban':
            room_changed(room)
        return Response(status=status.HTTP_204_NO_CONTENT)


class RestrictionView(ModerationWriteView):
    def delete(self, request, room_id, user_id):
        room = lock_room(request.user, room_id, moderating=True)
        lift_restriction(room, request.user, self.get_target(user_id))
        return Response(status=status.HTTP_204_NO_CONTENT)


class ModeratorView(ModerationWriteView):
    def delete(self, request, room_id, user_id):
        room = lock_room(request.user, room_id, moderating=True)
        set_moderator(room, request.user, self.get_target(user_id), is_moderator=False)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def put(self, request, room_id, user_id):
        room = lock_room(request.user, room_id, moderating=True)
        set_moderator(room, request.user, self.get_target(user_id), is_moderator=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MessageReportView(RoomView):
    throttle_classes = [RoomReportThrottle]

    def post(self, request, room_id, message_id):
        # Whoever can read a channel can report what is written in it, member or not
        room = get_object_or_404(Room, kind=Room.Kind.CHANNEL, pk=room_id)
        message = get_object_or_404(room.messages, pk=message_id)
        serializer = ReportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        report_message(room, request.user, message, **serializer.validated_data)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MessageReportsView(ModerationWriteView):
    def delete(self, request, room_id, message_id):
        room = lock_room(request.user, room_id, moderating=True)
        dismiss_reports(room, request.user, get_object_or_404(room.messages.select_related('sender'), pk=message_id))
        return Response(status=status.HTTP_204_NO_CONTENT)
