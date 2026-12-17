from django.db.models import BooleanField, Exists, OuterRef, Value
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated, IsAuthenticatedOrReadOnly
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from thenewboston.general.enums import MessageType, NotificationType
from thenewboston.general.pagination import CustomPageNumberPagination
from thenewboston.general.utils.text import truncate_text
from thenewboston.notifications.consumers import NotificationConsumer
from thenewboston.notifications.models import Notification
from thenewboston.notifications.serializers.notification import NotificationReadSerializer
from thenewboston.product_analytics.events import record_post_liked, safely_record
from thenewboston.users.serializers.user import UserReadSerializer

from ..filters.post_like import PostLikeFilter
from ..models import Follower, Post, PostLike
from ..serializers.post_like import PostLikeReadSerializer
from ..utils.images import get_post_image_thumbnail
from ..utils.live import stream_like


class PostLikeViewSet(viewsets.ReadOnlyModelViewSet):
    filter_backends = [DjangoFilterBackend]
    filterset_class = PostLikeFilter
    pagination_class = CustomPageNumberPagination
    permission_classes = [IsAuthenticatedOrReadOnly]
    # The id settles the order of likes created at the same moment, so a page never repeats or skips one
    queryset = PostLike.objects.select_related('user__connect_five_stats').order_by('-created_date', '-id')
    serializer_class = PostLikeReadSerializer

    def get_queryset(self):
        user = self.request.user

        if user.is_authenticated:
            self_following = Exists(Follower.objects.filter(follower_id=user.pk, following_id=OuterRef('user_id')))
        else:
            self_following = Value(False, output_field=BooleanField())

        return super().get_queryset().annotate(self_following=self_following)


class PostActionViewSet(GenericViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = PostLikeReadSerializer
    queryset = Post.objects.all()

    @action(detail=True, methods=['post'], url_path='like')
    def like(self, request, pk=None):
        post = self.get_object()
        like, created = PostLike.objects.get_or_create(post=post, user=request.user)

        if not created:
            return Response({'detail': 'You have already liked this post.'}, status=status.HTTP_400_BAD_REQUEST)

        safely_record(record_post_liked, like)
        stream_like(is_liked=True, post=post, user=request.user)

        if post.owner != request.user:
            self.notify_post_owner(post=post, liker=request.user, request=request)

        serializer = self.get_serializer(like)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @staticmethod
    def notify_post_owner(post, liker, request):
        notification = Notification.objects.create(
            owner=post.owner,
            payload={
                'post_id': post.id,
                'liker': UserReadSerializer(liker, context={'request': request}).data,
                'notification_type': NotificationType.POST_LIKE.value,
                'post_preview': truncate_text(post.content),
                'post_image_thumbnail': get_post_image_thumbnail(post, request),
                'post_created': post.created_date.isoformat(),
            },
        )

        notification_data = NotificationReadSerializer(notification, context={'request': request}).data

        NotificationConsumer.stream_notification(
            message_type=MessageType.CREATE_NOTIFICATION, notification_data=notification_data
        )

    @action(detail=True, methods=['post'], url_path='unlike')
    def unlike(self, request, pk=None):
        post = self.get_object()

        try:
            like = PostLike.objects.get(post=post, user=request.user)
            like.delete()
            stream_like(is_liked=False, post=post, user=request.user)
            return Response(status=status.HTTP_204_NO_CONTENT)
        except PostLike.DoesNotExist:
            return Response({'detail': 'You have not liked this post.'}, status=status.HTTP_400_BAD_REQUEST)
