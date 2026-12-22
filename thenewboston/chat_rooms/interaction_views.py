from django.db.models import BooleanField, Exists, OuterRef, Value
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticatedOrReadOnly
from rest_framework.response import Response

from thenewboston.general.pagination import CustomPageNumberPagination
from thenewboston.social.constants import MAX_REACTION_EMOJIS_PER_POST
from thenewboston.social.models import Follower
from thenewboston.social.serializers.post_like import PostLikeReadSerializer

from .interactions import create_comment, mentioned_user_ids, notify_activity, notify_comment, remove_stale_mentions
from .models import ModerationAction, Room, RoomMessage, RoomMessageLike, RoomMessageReaction
from .moderation import can_delete_message, check_can_write, record
from .querysets import comment_read_queryset
from .serializers import (
    RoomCommentCreateSerializer,
    RoomCommentEditSerializer,
    RoomMessageCommentSerializer,
    RoomMessageSerializer,
    RoomReactionSerializer,
)
from .services import lock_room, room_changed, visible_rooms
from .throttling import RoomMessageThrottle
from .views import RoomView


class ChannelInteractionView(RoomView):
    permission_classes = [IsAuthenticatedOrReadOnly]
    throttle_classes = [RoomMessageThrottle]

    @staticmethod
    def message(request, room_id, message_id, *, write=False, moderating=False):
        if write:
            room = lock_room(request.user, room_id, moderating=moderating)
            if not moderating:
                check_can_write(room, request.user)
        else:
            room = get_object_or_404(visible_rooms(request.user), pk=room_id)
        if room.kind != Room.Kind.CHANNEL:
            raise NotFound()
        # Scope both identifiers together. Recheck visibility at the data query, as on the room message endpoint.
        message = get_object_or_404(
            RoomMessage.objects.select_related('sender__connect_five_stats').filter(
                room_id=room_id, room__in=visible_rooms(request.user)
            ),
            pk=message_id,
        )
        message.room = room
        return message

    @staticmethod
    def changed(message):
        # A reply or emoji can belong to an older page. It does not advance the room's unread message cursor.
        room_changed(message.room, 'message', changed_message_id=message.pk)


class RoomCommentsView(ChannelInteractionView):
    def get(self, request, room_id, message_id):
        message = self.message(request, room_id, message_id)
        comments = comment_read_queryset().filter(message=message)
        return Response(
            {'results': RoomMessageCommentSerializer(comments, many=True, context={'request': request}).data}
        )

    def post(self, request, room_id, message_id):
        message = self.message(request, room_id, message_id, write=True)
        serializer = RoomCommentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        comment, created = create_comment(message=message, request=request, data=serializer.validated_data)
        if created:
            self.changed(message)
        comment = comment_read_queryset().get(pk=comment.pk)
        return Response(
            RoomMessageCommentSerializer(comment, context={'request': request}).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class RoomCommentView(ChannelInteractionView):
    def delete(self, request, room_id, message_id, comment_id):
        message = self.message(request, room_id, message_id, write=True, moderating=True)
        comment = get_object_or_404(message.comments.select_related('sender'), pk=comment_id)
        if not can_delete_message(message.room, request.user, comment):
            raise PermissionDenied('Only the sender or a moderator can delete a comment.')
        if comment.sender_id != request.user.pk:
            record(
                message.room,
                request.user,
                ModerationAction.Kind.DELETE_COMMENT,
                target=comment.sender,
                detail=comment.content[:200],
            )
        comment.delete()
        self.changed(message)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def patch(self, request, room_id, message_id, comment_id):
        message = self.message(request, room_id, message_id, write=True)
        comment = get_object_or_404(message.comments.select_related('sender__connect_five_stats'), pk=comment_id)
        if comment.sender_id != request.user.pk:
            raise PermissionDenied('Only the sender can change a comment.')
        serializer = RoomCommentEditSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        mentions = mentioned_user_ids(data)
        new_mentions = set(mentions) - set(comment.mentioned_users.values_list('pk', flat=True))
        if comment.content != data['content']:
            comment.content = data['content']
            comment.edited_date = timezone.now()
            comment.save(update_fields=['content', 'edited_date', 'modified_date'])
        comment.mentioned_users.set(mentions)
        remove_stale_mentions(comment, mentions)
        notify_comment(comment=comment, message=message, request=request, mention_ids=new_mentions, is_new=False)
        self.changed(message)
        comment = comment_read_queryset().get(pk=comment.pk)
        return Response(RoomMessageCommentSerializer(comment, context={'request': request}).data)


class RoomReactionView(ChannelInteractionView):
    @staticmethod
    def emoji(request):
        serializer = RoomReactionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data['emoji']

    def delete(self, request, room_id, message_id):
        message = self.message(request, room_id, message_id, write=True)
        deleted, _ = message.reactions.filter(user=request.user, emoji=self.emoji(request)).delete()
        if deleted:
            self.changed(message)
        return Response({'reactions': RoomMessageSerializer.get_reactions(message)})

    def post(self, request, room_id, message_id):
        message = self.message(request, room_id, message_id, write=True)
        emoji = self.emoji(request)
        used = set(message.reactions.values_list('emoji', flat=True))
        if emoji not in used and len(used) >= MAX_REACTION_EMOJIS_PER_POST:
            raise ValidationError(
                {'emoji': [f'A post can have {MAX_REACTION_EMOJIS_PER_POST} different reactions at most.']}
            )
        _, created = RoomMessageReaction.objects.get_or_create(message=message, user=request.user, emoji=emoji)
        if created:
            self.changed(message)
            notify_activity(message=message, actor=request.user, request=request, activity='reaction', emoji=emoji)
        return Response(
            {'reactions': RoomMessageSerializer.get_reactions(message)},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class RoomLikeView(ChannelInteractionView):
    @staticmethod
    def result(message, request):
        return {'like_count': message.likes.count(), 'is_liked': message.likes.filter(user=request.user).exists()}

    def delete(self, request, room_id, message_id):
        message = self.message(request, room_id, message_id, write=True)
        deleted, _ = message.likes.filter(user=request.user).delete()
        if deleted:
            self.changed(message)
        return Response(self.result(message, request))

    def put(self, request, room_id, message_id):
        message = self.message(request, room_id, message_id, write=True)
        _, created = RoomMessageLike.objects.get_or_create(message=message, user=request.user)
        if created:
            self.changed(message)
            notify_activity(message=message, actor=request.user, request=request, activity='like')
        return Response(
            self.result(message, request), status=status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )


class RoomLikesView(ChannelInteractionView):
    def get(self, request, room_id, message_id):
        message = self.message(request, room_id, message_id)
        following = (
            Exists(Follower.objects.filter(follower_id=request.user.pk, following_id=OuterRef('user_id')))
            if request.user.is_authenticated
            else Value(False, output_field=BooleanField())
        )
        likes = (
            message.likes.select_related('user__connect_five_stats')
            .annotate(self_following=following)
            .order_by('-created_date', '-id')
        )
        paginator = CustomPageNumberPagination()
        page = paginator.paginate_queryset(likes, request, view=self)
        return paginator.get_paginated_response(
            PostLikeReadSerializer(page, many=True, context={'request': request}).data
        )
