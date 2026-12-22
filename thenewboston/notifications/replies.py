from django.db.models import BigIntegerField, Case, Count, Exists, F, Max, OuterRef, Q, TextField, When, Window
from django.db.models.functions import Cast

from thenewboston.general.enums import NotificationType
from thenewboston.general.utils.text import truncate_text
from thenewboston.social.models import Comment

from .models import Notification


def reply_updates(user, limit, *, offset=0):
    """Count and page through unread replies and mentions that still lead to a comment in #general."""
    mention = NotificationType.COMMENT_MENTION.value
    reply = NotificationType.POST_COMMENT.value
    # An edit can add or remove a mention. Use the live author, text and audience, not the notification snapshot.
    comments = (
        Comment.objects.filter(post__recipient__isnull=True)
        .exclude(owner=user)
        .filter(Q(post__owner=user) | Q(mentioned_users=user))
    )
    target = Case(When(payload__notification_type=mention, then='payload__comment_id'), default='payload__comment__id')
    # Old notices carried only text. Guard the cast so a malformed key cannot break other updates.
    notices = (
        Notification.objects.filter(owner=user, payload__notification_type__in=[reply, mention])
        .alias(comment_key=Cast(target, TextField()), post_key=Cast('payload__post_id', TextField()))
        .annotate(
            comment_id=Case(When(comment_key__regex=r'^[1-9][0-9]{0,17}$', then=Cast('comment_key', BigIntegerField())))
        )
        .filter(
            Exists(
                comments.alias(post_key=Cast('post_id', TextField())).filter(
                    pk=OuterRef('comment_id'), post_key=OuterRef('post_key')
                )
            )
        )
        # An edit mentioning the post owner can generate a second notification. Once the newest notice has
        # been read, the original one must not bring the same reply back into this list.
        .values('comment_id')
        .annotate(notification_id=Max('pk'), updated_at=Max('created_date'), total=Window(Count('*')))
        .alias(newest_unread=Max('pk', filter=Q(is_read=False)))
        .filter(notification_id=F('newest_unread'))
        .order_by('-updated_at', '-notification_id')
    )
    rows = list(notices[offset : offset + limit])
    if not rows:
        return (notices.count() if offset or not limit else 0), []

    by_id = {
        comment.pk: comment
        for comment in comments.filter(pk__in=[row['comment_id'] for row in rows])
        .select_related('owner', 'post')
        .only('content', 'owner__username', 'post__owner_id')
    }
    return rows[0]['total'], [
        {
            'kind': 'reply',
            'id': row['notification_id'],
            'post_id': comment.post_id,
            'comment_id': comment.pk,
            'mentioned': comment.post.owner_id != user.pk,
            'username': comment.owner.username,
            'preview': truncate_text(comment.content),
            'updated_at': row['updated_at'],
        }
        for row in rows
        if (comment := by_id.get(row['comment_id']))
    ]
