from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from thenewboston.chat_rooms.models import Room, RoomMessage, RoomMessageComment, RoomMessageImage, RoomMessageLike
from thenewboston.social.constants import POPULAR_POST_PERIOD, POPULAR_POSTS_LIMIT
from thenewboston.social.models import Post, PostLike

pytestmark = pytest.mark.django_db


def url(room):
    return f'/api/rooms/{room.pk}/popular'


def make_message(*, room, sender, commenters=(), likers=(), **kwargs):
    message = RoomMessage.objects.create(room=room, sender=sender, **kwargs)
    for user in commenters:
        RoomMessageComment.objects.create(message=message, sender=user, content='A reply')
    for user in likers:
        RoomMessageLike.objects.create(message=message, user=user)
    return message


def test_channel_popular_posts_are_scoped_ranked_and_recent(api_client, channel, group, bucky):
    amy, rob, zoe = baker.make('users.User', _quantity=3)
    other_channel = Room.objects.create(name='bonsai', kind=Room.Kind.CHANNEL, owner=bucky)
    liked = make_message(room=channel, sender=bucky, likers=[amy, rob])
    chatty = make_message(room=channel, sender=bucky, commenters=[amy, amy, amy, bucky, bucky], likers=[bucky])
    discussed = make_message(room=channel, sender=bucky, commenters=[amy, rob], likers=[zoe])
    make_message(room=channel, sender=bucky, commenters=[bucky], likers=[bucky])
    make_message(room=channel, sender=bucky)
    make_message(room=other_channel, sender=bucky, commenters=[amy, rob, zoe], likers=[amy, rob, zoe])
    make_message(room=group, sender=bucky, likers=[amy, rob, zoe])
    general = Post.objects.create(owner=bucky, content='General')
    PostLike.objects.create(post=general, user=amy)
    old = make_message(room=channel, sender=bucky, likers=[amy, rob, zoe])
    RoomMessage.objects.filter(pk=old.pk).update(
        created_date=timezone.now() - POPULAR_POST_PERIOD - timedelta(minutes=1)
    )

    response = api_client.get(url(channel))

    assert response.status_code == 200
    assert [post['id'] for post in response.data] == [discussed.pk, liked.pk, chatty.pk]
    assert (response.data[0]['like_count'], response.data[0]['comment_count']) == (1, 2)
    assert (response.data[2]['like_count'], response.data[2]['comment_count']) == (1, 5)
    assert all(post['is_liked'] is False for post in response.data)
    assert [post['id'] for post in api_client.get('/api/posts/popular').data] == [general.pk]


@pytest.mark.parametrize('authenticated', [False, True])
def test_channel_previews_are_compact_and_use_fixed_queries(
    api_client, authenticated_api_client, authenticated, channel, bucky, dmitry
):
    client = authenticated_api_client if authenticated else api_client

    def read():
        with CaptureQueriesContext(connection) as queries:
            response = client.get(url(channel))
        assert response.status_code == 200
        return response.data, len(queries)

    message = make_message(room=channel, sender=dmitry, likers=[bucky], content='a' * 300)
    image = RoomMessageImage.objects.create(
        room=channel, message=message, uploader=dmitry, image='chat/photo.png', width=800, height=600
    )
    (preview,), single_count = read()
    for _ in range(POPULAR_POSTS_LIMIT):
        make_message(room=channel, sender=dmitry, likers=[bucky])
    posts, full_count = read()

    assert preview['content'] == 'a' * 100 + '...'
    assert preview['cover_image'] == {
        'id': image.pk,
        'image': 'http://localhost:8000/media/chat/photo.png',
        'thumbnail': None,
        'width': 800,
        'height': 600,
    }
    assert preview['owner'] == {
        'avatar': None,
        'avatar_thumbnail': None,
        'id': dmitry.pk,
        'username': dmitry.username,
    }
    assert preview['is_liked'] is authenticated
    assert len(posts) == POPULAR_POSTS_LIMIT
    assert posts[0]['cover_image'] is None
    assert full_count == single_count


def test_channel_liked_state_is_personal_and_updates_after_changes(
    api_client, authenticated_api_client, dmitry_client, channel, bucky, dmitry, outsider
):
    message = make_message(room=channel, sender=dmitry, likers=[outsider, bucky])

    def is_liked(client):
        return client.get(url(channel)).data[0]['is_liked']

    assert is_liked(api_client) is False
    assert is_liked(authenticated_api_client) is True
    assert is_liked(dmitry_client) is False
    RoomMessageLike.objects.filter(message=message, user=bucky).delete()
    assert is_liked(authenticated_api_client) is False
    RoomMessageLike.objects.create(message=message, user=bucky)
    assert is_liked(authenticated_api_client) is True


def test_public_popular_posts_are_readable_without_membership(api_client, outsider_client, channel, bucky, dmitry):
    message = make_message(room=channel, sender=bucky, likers=[dmitry])
    for client in (api_client, outsider_client):
        response = client.get(url(channel))
        assert response.status_code == 200
        assert [post['id'] for post in response.data] == [message.pk]


def test_private_groups_and_missing_rooms_never_return_popular_posts(
    api_client, authenticated_api_client, outsider_client, group, bucky, dmitry
):
    make_message(room=group, sender=bucky, likers=[dmitry])
    for client in (api_client, authenticated_api_client, outsider_client):
        assert client.get(url(group)).status_code == 404
        assert client.get('/api/rooms/999999999/popular').status_code == 404


def test_empty_channels_return_an_empty_popular_list(api_client, channel):
    response = api_client.get(url(channel))
    assert response.status_code == 200
    assert response.data == []


def test_equal_scores_use_most_recent_id_first(api_client, channel, bucky, dmitry):
    older = make_message(room=channel, sender=bucky, likers=[dmitry])
    newer = make_message(room=channel, sender=bucky, likers=[dmitry])
    assert [post['id'] for post in api_client.get(url(channel)).data] == [newer.pk, older.pk]
