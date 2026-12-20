"""
Tell the open home feeds about changes to posts. The messages go out once the change is committed, and a failure to send
one is only logged: the change itself stands, and the feeds catch up the next time they load the posts.

Transfers are posts too, but the home feed leaves them out, so nothing about them is sent. Only the removal of a comment
goes out wherever it was, since its post may be gone already, and the feeds ignore a comment that they do not have.
"""

from django.db import transaction

from thenewboston.general.enums import MessageType

from .reactions import get_post_reactions
from ..consumers import FeedConsumer
from ..models import PostLike


def _stream(message_type, **details):
    FeedConsumer.stream({'type': message_type.value, **details})


def _stream_on_commit(message_type, **details):
    transaction.on_commit(lambda: _stream(message_type, **details), robust=True)


def stream_comment(*, comment, comment_data, is_new):
    if comment.post.recipient_id is None:
        message_type = MessageType.CREATE_COMMENT if is_new else MessageType.UPDATE_COMMENT
        _stream_on_commit(message_type, comment=comment_data)


def stream_comment_removal(comment):
    _stream_on_commit(MessageType.DELETE_COMMENT, comment_id=comment.pk, post_id=comment.post_id)


def stream_like(*, is_liked, post, user):
    if post.recipient_id is not None:
        return

    def stream():
        # Counted after the commit, so the last of several likes at the same moment reports all of them
        _stream(
            MessageType.UPDATE_POST_LIKES,
            is_liked=is_liked,
            like_count=PostLike.objects.filter(post_id=post.pk).count(),
            post_id=post.pk,
            user_id=user.pk,
        )

    transaction.on_commit(stream, robust=True)


def stream_reactions(post):
    if post.recipient_id is not None:
        return

    def stream():
        # Read after the commit, for the same reason as the likes. Nothing of the post is cached on this copy of it.
        _stream(MessageType.UPDATE_POST_REACTIONS, post_id=post.pk, reactions=get_post_reactions(post))

    transaction.on_commit(stream, robust=True)


def stream_post(*, is_new, post, post_data):
    if post.recipient_id is None:
        # `is_liked` is about the author of the request, not about whoever receives this
        shared_data = {key: value for key, value in post_data.items() if key != 'is_liked'}
        _stream_on_commit(MessageType.CREATE_POST if is_new else MessageType.UPDATE_POST, post=shared_data)


def stream_post_removal(post):
    if post.recipient_id is None:
        _stream_on_commit(MessageType.DELETE_POST, post_id=post.pk)


def stream_typing(user):
    """Tells the open home feeds that a member is writing a post. Nothing is stored, so nothing waits for a commit."""
    _stream(MessageType.UPDATE_FEED_TYPING, user={'id': user.pk, 'username': user.username})
