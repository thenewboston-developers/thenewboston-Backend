from django.contrib.auth import get_user_model
from django.db.models import Count, Exists, F, OuterRef, Prefetch, Q, Value
from django.utils import timezone

from .reactions import get_reaction_read_queryset
from ..constants import POPULAR_POST_PERIOD, POPULAR_POSTS_LIMIT
from ..models import Comment, Post, PostLike

User = get_user_model()


def get_comment_read_queryset():
    return Comment.objects.select_related('owner__connect_five_stats', 'price_currency').prefetch_related(
        Prefetch('mentioned_users', queryset=User.objects.select_related('connect_five_stats'))
    )


def get_popular_posts_queryset(user):
    """The recent posts of the home feed that the most people responded to. Authors do not count on their own posts."""
    fans = Count('likes__user', distinct=True, filter=~Q(likes__user=F('owner')))
    commenters = Count('comments__owner', distinct=True, filter=~Q(comments__owner=F('owner')))
    posts = Post.objects.filter(created_date__gte=timezone.now() - POPULAR_POST_PERIOD, recipient__isnull=True)
    is_liked = (
        Exists(PostLike.objects.filter(post_id=OuterRef('pk'), user=user)) if user.is_authenticated else Value(False)
    )
    return (
        posts.annotate(
            comment_count=Count('comments', distinct=True),
            like_count=Count('likes', distinct=True),
            is_liked=is_liked,
            response_count=fans + commenters,
        )
        .filter(response_count__gt=0)
        .select_related('owner')
        .prefetch_related('images')
        .order_by('-response_count', '-pk')[:POPULAR_POSTS_LIMIT]
    )


def get_post_read_queryset():
    return Post.objects.select_related(
        'owner__connect_five_stats',
        'price_currency',
        'recipient__connect_five_stats',
    ).prefetch_related(
        Prefetch(
            'comments',
            queryset=get_comment_read_queryset().select_related('price_currency__owner__connect_five_stats'),
        ),
        'images',
        'likes',
        Prefetch('mentioned_users', queryset=User.objects.select_related('connect_five_stats')),
        Prefetch('reactions', queryset=get_reaction_read_queryset()),
    )
