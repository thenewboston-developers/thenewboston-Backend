from django.db.models import BooleanField, Exists, OuterRef, Value
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import serializers, status, viewsets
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

from ..constants import MAX_REACTION_EMOJIS_PER_POST
from ..filters.post_like import PostLikeFilter
from ..models import Follower, Post, PostLike, PostReaction
from ..serializers.post_like import PostLikeReadSerializer
from ..utils.images import get_post_image_thumbnail
from ..utils.live import stream_like, stream_reactions
from ..utils.reactions import get_post_reactions, is_emoji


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

    @staticmethod
    def notify_post_owner_of_reaction(post, reaction, request):
        Notification(
            owner=post.owner,
            payload={
                'post_id': post.id,
                'emoji': reaction.emoji,
                'reactor': UserReadSerializer(reaction.user, context={'request': request}).data,
                'notification_type': NotificationType.POST_REACTION.value,
                'post_preview': truncate_text(post.content),
                'post_image_thumbnail': get_post_image_thumbnail(post, request),
                'post_created': post.created_date.isoformat(),
            },
        ).save(should_stream=True)

    @action(detail=True, methods=['post'], url_path='react')
    def react(self, request, pk=None):
        """
        Adds one emoji of the user to the post. Asking for an emoji that is there already changes nothing, so a click
        that is sent twice is not an error. Returns the reactions of the post.
        """
        # Locked, so two requests at the same moment cannot both add the last emoji the post has room for
        post = self.get_object_for_update()
        emoji = self.get_emoji(request)
        used = set(PostReaction.objects.filter(post=post).values_list('emoji', flat=True))

        if emoji not in used and len(used) >= MAX_REACTION_EMOJIS_PER_POST:
            raise serializers.ValidationError(
                {'emoji': [f'A post can have {MAX_REACTION_EMOJIS_PER_POST} different reactions at most.']}
            )

        reaction, created = PostReaction.objects.get_or_create(post=post, user=request.user, emoji=emoji)

        if created:
            stream_reactions(post)

            # The author hears of the first emoji. More from the same user, or one that comes back, would only nag.
            if post.owner_id != request.user.pk and not self.has_told_owner(post, request.user):
                self.notify_post_owner_of_reaction(post=post, reaction=reaction, request=request)

        return Response(
            {'reactions': get_post_reactions(post)},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    @action(detail=True, methods=['post'], url_path='unreact')
    def unreact(self, request, pk=None):
        """Takes one emoji of the user off the post, if it is there. Returns the reactions of the post."""
        post = self.get_object()
        deleted, _ = PostReaction.objects.filter(post=post, user=request.user, emoji=self.get_emoji(request)).delete()

        if deleted:
            stream_reactions(post)

        return Response({'reactions': get_post_reactions(post)})

    @staticmethod
    def get_emoji(request):
        emoji = request.data.get('emoji')
        emoji = emoji.strip() if isinstance(emoji, str) else emoji

        if not is_emoji(emoji):
            raise serializers.ValidationError({'emoji': ['Choose one emoji.']})

        return emoji

    def get_object_for_update(self):
        post = self.get_object()
        return Post.objects.select_for_update().get(pk=post.pk)

    @staticmethod
    def has_told_owner(post, user):
        return Notification.objects.filter(
            owner=post.owner_id,
            payload__notification_type=NotificationType.POST_REACTION.value,
            payload__post_id=post.pk,
            payload__reactor__id=user.pk,
        ).exists()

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
