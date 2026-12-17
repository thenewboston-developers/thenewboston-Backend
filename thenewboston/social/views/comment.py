from django.db import transaction
from rest_framework import status, viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from thenewboston.general.enums import MessageType, NotificationType
from thenewboston.general.permissions import IsObjectOwnerOrReadOnly
from thenewboston.general.utils.text import truncate_text
from thenewboston.notifications.consumers import NotificationConsumer
from thenewboston.notifications.models.notification import Notification
from thenewboston.notifications.serializers.notification import NotificationReadSerializer
from thenewboston.product_analytics.events import record_comment_created, safely_record
from thenewboston.users.serializers.user import UserReadSerializer

from ..pagination import CommentPagination
from ..serializers.comment import CommentReadSerializer, CommentUpdateSerializer, CommentWriteSerializer
from ..utils.images import get_post_image_thumbnail
from ..utils.live import stream_comment
from ..utils.mentions import notify_mentioned_users_in_comment
from ..utils.querysets import get_comment_read_queryset


class CommentViewSet(viewsets.ModelViewSet):
    pagination_class = CommentPagination
    permission_classes = [IsAuthenticated, IsObjectOwnerOrReadOnly]
    queryset = get_comment_read_queryset()

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        comment = serializer.save()
        new_mentions = getattr(comment, '_new_mention_ids', None)
        comment = get_comment_read_queryset().select_related('post__owner').get(pk=comment.pk)
        safely_record(record_comment_created, comment)
        read_serializer = CommentReadSerializer(comment, context={'request': request})
        stream_comment(comment=comment, comment_data=read_serializer.data, is_new=True)

        if new_mentions:
            transaction.on_commit(
                lambda comment=comment, mentioned_user_ids=new_mentions: notify_mentioned_users_in_comment(
                    comment=comment, mentioned_user_ids=mentioned_user_ids, request=request
                )
            )

        if comment.post.owner != comment.owner:
            post_owner_was_mentioned = comment.mentioned_users.filter(id=comment.post.owner.id).exists()
            if not post_owner_was_mentioned:
                self.notify_post_owner(comment=comment, request=request)

        return Response(read_serializer.data, status=status.HTTP_201_CREATED)

    def get_serializer_class(self):
        if self.action == 'create':
            return CommentWriteSerializer

        if self.action in ['partial_update', 'update']:
            return CommentUpdateSerializer

        return CommentReadSerializer

    @staticmethod
    def notify_post_owner(comment, request):
        post = comment.post
        notification = Notification.objects.create(
            owner=post.owner,
            payload={
                'post_id': post.id,
                'commenter': UserReadSerializer(comment.owner, context={'request': request}).data,
                'comment': CommentReadSerializer(comment, context={'request': request}).data,
                'notification_type': NotificationType.POST_COMMENT.value,
                'post_preview': truncate_text(post.content),
                'comment_preview': truncate_text(comment.content),
                'post_image_thumbnail': get_post_image_thumbnail(post, request),
                'post_created': post.created_date.isoformat(),
            },
        )

        notification_data = NotificationReadSerializer(notification, context={'request': request}).data

        NotificationConsumer.stream_notification(
            message_type=MessageType.CREATE_NOTIFICATION, notification_data=notification_data
        )

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, context={'request': request}, partial=partial)
        serializer.is_valid(raise_exception=True)
        comment = serializer.save()

        new_mentions = getattr(comment, '_new_mention_ids', None)
        comment = get_comment_read_queryset().select_related('post').get(pk=comment.pk)
        if new_mentions:
            transaction.on_commit(
                lambda comment=comment, new_mentions=new_mentions: notify_mentioned_users_in_comment(
                    comment=comment, mentioned_user_ids=new_mentions, request=request
                )
            )

        read_serializer = CommentReadSerializer(comment, context={'request': request})
        stream_comment(comment=comment, comment_data=read_serializer.data, is_new=False)

        return Response(read_serializer.data)
