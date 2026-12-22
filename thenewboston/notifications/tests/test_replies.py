import pytest
from model_bakery import baker

from thenewboston.notifications.models import Notification
from thenewboston.notifications.replies import reply_updates
from thenewboston.social.models import Comment, Post
from thenewboston.users.models import User


def notify(user, target, **overrides):
    return Notification.objects.create(
        owner=user,
        payload={
            'notification_type': 'POST_COMMENT',
            'post_id': target.post_id,
            'comment': {'id': target.pk},
            **overrides,
        },
    )


@pytest.mark.django_db
def test_replies_show_live_content_and_only_current_mentions_on_other_posts(bucky, django_assert_num_queries):
    author = baker.make(User, username='friend')
    reply = baker.make(Comment, post__owner=bucky, owner=author, content='First draft')
    notice = notify(bucky, reply)
    Comment.objects.filter(pk=reply.pk).update(content='Edited ' + 'x' * 100)
    mention = baker.make(Comment, owner=author, content='Hi @bucky')
    mention.mentioned_users.add(bucky)
    newer = notify(bucky, mention, notification_type='COMMENT_MENTION', comment_id=mention.pk)

    with django_assert_num_queries(2):
        count, rows = reply_updates(bucky, 5)
        assert count == 2
        assert rows == [
            {
                'kind': 'reply',
                'id': newer.pk,
                'post_id': mention.post_id,
                'comment_id': mention.pk,
                'mentioned': True,
                'username': 'friend',
                'preview': 'Hi @bucky',
                'updated_at': newer.created_date,
            },
            {
                'kind': 'reply',
                'id': notice.pk,
                'post_id': reply.post_id,
                'comment_id': reply.pk,
                'mentioned': False,
                'username': 'friend',
                'preview': 'Edited ' + 'x' * 93 + '...',
                'updated_at': notice.created_date,
            },
        ]
    mention.mentioned_users.clear()
    assert [row['id'] for row in reply_updates(bucky, 5)[1]] == [notice.pk]
    assert not Notification.objects.filter(owner=bucky, is_read=True).exists()


@pytest.mark.django_db
def test_replies_validate_and_deduplicate_before_pagination(bucky):
    post = baker.make(Post, owner=bucky)
    first, second = baker.make(Comment, post=post, _quantity=2)
    older = notify(bucky, first)
    notify(bucky, second)
    newer = notify(bucky, second, notification_type='COMMENT_MENTION', comment_id=second.pk)

    notify(bucky, first, post_id=post.pk + 1)
    notify(bucky, first, notification_type='POST_LIKE')
    notify(bucky, first, comment='A legacy notice with no id')
    notify(bucky, first, comment={'id': 'bad'})
    notify(bucky, first, comment={'id': 2**80})
    notify(bucky, first, comment={'id': second.pk + 100})
    notify(bucky, baker.make(Comment, post=post, owner=bucky))
    notify(bucky, baker.make(Comment, post__owner=bucky, post__recipient=baker.make(User)))
    notify(baker.make(User), first)
    read = notify(bucky, baker.make(Comment, post=post))
    Notification.objects.filter(pk=read.pk).update(is_read=True)

    count, page = reply_updates(bucky, 1)
    assert count == 2
    assert [row['id'] for row in page] == [newer.pk]
    count, page = reply_updates(bucky, 1, offset=1)
    assert count == 2
    assert [row['id'] for row in page] == [older.pk]
    assert reply_updates(bucky, 1, offset=2) == (2, [])
    assert reply_updates(bucky, 0) == (2, [])


@pytest.mark.django_db
def test_reading_newest_notice_for_a_reply_does_not_resurface_the_older_one(bucky, authenticated_api_client):
    comment = baker.make(Comment, post__owner=bucky, content='Hello')
    original = notify(bucky, comment)
    comment.mentioned_users.add(bucky)
    edited = notify(bucky, comment, notification_type='COMMENT_MENTION', comment_id=comment.pk)

    assert [row['id'] for row in reply_updates(bucky, 5)[1]] == [edited.pk]
    response = authenticated_api_client.patch(f'/api/notifications/{edited.pk}', {'is_read': True}, format='json')
    assert response.status_code == 200
    assert reply_updates(bucky, 5) == (0, [])
    original.refresh_from_db()
    assert not original.is_read
