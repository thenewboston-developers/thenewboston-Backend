import re

from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated, IsAuthenticatedOrReadOnly
from rest_framework.response import Response
from rest_framework.views import APIView

from thenewboston.direct_messages.serializers import ConversationUserSerializer, MessagePageSerializer
from thenewboston.general.pagination import CustomPageNumberPagination

from .models import Room
from .serializers import (
    AddMembersSerializer,
    MarkReadSerializer,
    MessageCreateSerializer,
    MessageEditSerializer,
    RoomCreateSerializer,
    RoomMessageSerializer,
    RoomSerializer,
)
from .services import (
    add_group_members,
    check_group_owner,
    create_room,
    join_channel,
    last_post_channel_id,
    leave_room,
    lock_room,
    notify,
    room_changed,
    room_summaries,
    visible_rooms,
)
from .throttling import RoomCreationThrottle, RoomMembershipThrottle, RoomMessageThrottle


def room_detail(request, room_id):
    room = get_object_or_404(room_summaries(request.user), pk=room_id)
    data = RoomSerializer(room).data
    if room.kind == Room.Kind.GROUP:
        members = room.memberships.filter(room__in=visible_rooms(request.user)).select_related('user').order_by('pk')
        data['members'] = ConversationUserSerializer(
            [member.user for member in members], many=True, context={'request': request}
        ).data
    return data


class RoomView(APIView):
    permission_classes = [IsAuthenticated]

    def get_throttles(self):
        return [] if self.request.method in ('GET', 'HEAD', 'OPTIONS') else super().get_throttles()


class RoomsView(RoomView):
    throttle_classes = [RoomCreationThrottle]

    def get(self, request):
        rooms = room_summaries(request.user).filter(is_member=True).order_by('name', 'pk')
        return Response({'results': RoomSerializer(rooms, many=True).data})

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
        return paginator.get_paginated_response(RoomSerializer(page, many=True).data)


class RoomDetailView(RoomView):
    permission_classes = [IsAuthenticatedOrReadOnly]

    def get(self, request, room_id):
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
        messages = room.messages.filter(room__in=visible).select_related('sender').order_by('-pk')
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
        serializer = MessageCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        # A retry waits for the room lock before looking up the previous send.
        if client_id := data.get('client_id'):
            message = room.messages.filter(sender=request.user, client_id=client_id).first()
            if message:
                return Response(RoomMessageSerializer(message, context={'request': request}).data)
        message = room.messages.create(sender=request.user, **data)
        room.memberships.filter(user=request.user).update(last_read_message_id=message.pk)
        room_changed(room, 'message')
        return Response(
            RoomMessageSerializer(message, context={'request': request}).data, status=status.HTTP_201_CREATED
        )


class RoomMessageView(RoomView):
    throttle_classes = [RoomMessageThrottle]

    @staticmethod
    def own_message(request, room_id, message_id):
        room = lock_room(request.user, room_id)
        message = get_object_or_404(room.messages, pk=message_id)
        if message.sender_id != request.user.pk:
            raise PermissionDenied('Only the sender can change a message.')
        message.sender = request.user
        return room, message

    def delete(self, request, room_id, message_id):
        room, message = self.own_message(request, room_id, message_id)
        message.delete()
        room_changed(room, 'message', changed_message_id=message_id)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def patch(self, request, room_id, message_id):
        room, message = self.own_message(request, room_id, message_id)
        serializer = MessageEditSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        content = serializer.validated_data['content']
        if message.content != content:
            message.content = content
            message.edited_date = timezone.now()
            message.save(update_fields=['content', 'edited_date', 'modified_date'])
            room_changed(room, 'message', changed_message_id=message_id)
        return Response(RoomMessageSerializer(message, context={'request': request}).data)
