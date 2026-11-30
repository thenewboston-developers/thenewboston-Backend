from django.db.models import BooleanField, Exists, OuterRef, Value
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status, viewsets
from rest_framework.permissions import IsAuthenticatedOrReadOnly
from rest_framework.response import Response

from thenewboston.general.enums import MessageType, NotificationType
from thenewboston.general.pagination import CustomPageNumberPagination
from thenewboston.general.permissions import IsObjectFollowerOrReadOnly
from thenewboston.notifications.consumers import NotificationConsumer
from thenewboston.notifications.models import Notification
from thenewboston.notifications.serializers.notification import NotificationReadSerializer
from thenewboston.product_analytics.events import record_user_followed, safely_record
from thenewboston.users.serializers.user import UserReadSerializer

from ..filters.follower import FollowerFilter
from ..models import Follower
from ..serializers.follower import FollowerCreateSerializer, FollowerReadSerializer


class FollowerViewSet(viewsets.ModelViewSet):
    filter_backends = [DjangoFilterBackend]
    filterset_class = FollowerFilter
    pagination_class = CustomPageNumberPagination
    permission_classes = [IsAuthenticatedOrReadOnly, IsObjectFollowerOrReadOnly]
    queryset = Follower.objects.all()

    def get_queryset(self):
        user = self.request.user

        # How the member who is asking stands to both members of each row. A list of followers shows the `follower`
        # of its rows and a list of followed members the `following`, so both get the two directions
        if user.is_authenticated:
            relationships = {
                'follower_follows_self': self.is_following(OuterRef('follower_id'), user.pk),
                'following_follows_self': self.is_following(OuterRef('following_id'), user.pk),
                'self_following': self.is_following(user.pk, OuterRef('follower_id')),
                'self_follows_following': self.is_following(user.pk, OuterRef('following_id')),
            }
        else:
            relationships = {
                name: Value(False, output_field=BooleanField())
                for name in (
                    'follower_follows_self',
                    'following_follows_self',
                    'self_following',
                    'self_follows_following',
                )
            }

        # Newest first, with the row itself as the tie-breaker, so no row repeats or goes missing between pages
        return (
            super()
            .get_queryset()
            .select_related('follower__connect_five_stats', 'following__connect_five_stats')
            .annotate(**relationships)
            .order_by('-created_date', '-pk')
        )

    @staticmethod
    def is_following(follower_id, following_id):
        return Exists(Follower.objects.filter(follower_id=follower_id, following_id=following_id))

    @staticmethod
    def notify_profile_owner(follower, request):
        notification = Notification.objects.create(
            owner=follower.following,
            payload={
                'follower': UserReadSerializer(follower.follower, context={'request': request}).data,
                'notification_type': NotificationType.PROFILE_FOLLOW.value,
            },
        )

        notification_data = NotificationReadSerializer(notification, context={'request': request}).data

        NotificationConsumer.stream_notification(
            message_type=MessageType.CREATE_NOTIFICATION, notification_data=notification_data
        )

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        follower = serializer.save()
        safely_record(record_user_followed, follower)
        self.notify_profile_owner(follower, request)
        # The new row is read once more, so every response describes a row the same way
        follower = self.get_queryset().get(pk=follower.pk)
        read_serializer = FollowerReadSerializer(follower, context={'request': request})

        return Response(read_serializer.data, status=status.HTTP_201_CREATED)

    def destroy(self, request, *args, **kwargs):
        following_id = kwargs.get('pk')
        follower = request.user
        follower_relationship = Follower.objects.filter(follower=follower, following_id=following_id)
        follower_relationship.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def get_serializer_class(self):
        if self.action == 'create':
            return FollowerCreateSerializer

        return FollowerReadSerializer
