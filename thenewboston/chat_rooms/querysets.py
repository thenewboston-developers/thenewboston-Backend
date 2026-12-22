from django.contrib.auth import get_user_model
from django.db.models import Count, Exists, F, OuterRef, Prefetch, Q, Value
from django.utils import timezone

from thenewboston.social.constants import POPULAR_POST_PERIOD, POPULAR_POSTS_LIMIT

from .models import Room, RoomMessage, RoomMessageComment, RoomMessageLike, RoomMessageReaction


def popular_messages_queryset(room, user):
    """Rank root posts within one public channel, using the same weekly rules as #general."""
    fans = Count('likes__user', distinct=True, filter=~Q(likes__user=F('sender')))
    commenters = Count('comments__sender', distinct=True, filter=~Q(comments__sender=F('sender')))
    is_liked = (
        Exists(RoomMessageLike.objects.filter(message_id=OuterRef('pk'), user=user))
        if user.is_authenticated
        else Value(False)
    )
    return (
        RoomMessage.objects.filter(
            room=room, room__kind=Room.Kind.CHANNEL, created_date__gte=timezone.now() - POPULAR_POST_PERIOD
        )
        .annotate(
            comment_count=Count('comments', distinct=True),
            is_liked=is_liked,
            like_count=Count('likes', distinct=True),
            response_count=fans + commenters,
        )
        .filter(response_count__gt=0)
        .select_related('sender')
        .prefetch_related('images')
        .order_by('-response_count', '-pk')[:POPULAR_POSTS_LIMIT]
    )


def comment_read_queryset():
    return RoomMessageComment.objects.select_related(
        'sender__connect_five_stats', 'price_currency__owner__connect_five_stats'
    ).prefetch_related(
        Prefetch('mentioned_users', queryset=get_user_model().objects.select_related('connect_five_stats'))
    )


def message_read_queryset():
    """Load channel post interactions in fixed queries, also for pages containing older messages."""
    return RoomMessage.objects.select_related('sender').prefetch_related(
        'images',
        Prefetch('comments', queryset=comment_read_queryset()),
        Prefetch('likes', queryset=RoomMessageLike.objects.only('message_id', 'user_id')),
        Prefetch(
            'reactions',
            queryset=RoomMessageReaction.objects.select_related('user').only(
                'emoji', 'message_id', 'user_id', 'user__username'
            ),
        ),
    )
