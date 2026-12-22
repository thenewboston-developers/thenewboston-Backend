from django.contrib.auth import get_user_model
from django.db.models import Prefetch

from .models import RoomMessage, RoomMessageComment, RoomMessageLike, RoomMessageReaction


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
