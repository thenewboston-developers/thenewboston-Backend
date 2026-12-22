from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from thenewboston.social.constants import POPULAR_POST_PERIOD, POPULAR_POSTS_LIMIT
from thenewboston.social.models import Comment, Post, PostImage, PostLike

pytestmark = pytest.mark.django_db
URL = '/api/posts/popular'


def make_post(*, commenters=(), likers=(), **kwargs):
    post = baker.make(Post, **kwargs)
    for user in commenters:
        baker.make(Comment, post=post, owner=user)
    for user in likers:
        baker.make(PostLike, post=post, user=user)
    return post


def test_visitors_see_recent_posts_ranked_by_how_many_people_responded(api_client, bucky):
    amy, rob, zoe = baker.make('users.User', _quantity=3)
    liked = make_post(owner=bucky, likers=[amy, rob])
    # One person writing a lot counts once, and the author does not count at all
    chatty = make_post(owner=bucky, commenters=[amy, amy, amy, bucky, bucky], likers=[bucky])
    discussed = make_post(owner=bucky, commenters=[amy, rob], likers=[zoe])
    make_post(owner=bucky, commenters=[bucky], likers=[bucky])
    make_post(owner=bucky, likers=[amy, rob, zoe], recipient=amy)
    old = make_post(owner=bucky, likers=[amy, rob, zoe])
    Post.objects.filter(pk=old.pk).update(created_date=timezone.now() - POPULAR_POST_PERIOD - timedelta(minutes=1))

    response = api_client.get(URL)

    assert response.status_code == 200
    assert [post['id'] for post in response.data] == [discussed.pk, liked.pk, chatty.pk]
    assert (response.data[0]['like_count'], response.data[0]['comment_count']) == (1, 2)
    assert (response.data[2]['like_count'], response.data[2]['comment_count']) == (1, 5)


def test_popular_posts_are_short_previews_loaded_with_a_fixed_number_of_queries(api_client, bucky):
    fan = baker.make('users.User')

    def count_queries():
        with CaptureQueriesContext(connection) as queries:
            response = api_client.get(URL)
        return response.data, len(queries)

    post = make_post(owner=bucky, likers=[fan], content='a' * 300)
    image = baker.make(PostImage, post=post, owner=bucky, image='images/photo.png')
    (preview,), single_count = count_queries()
    for _ in range(POPULAR_POSTS_LIMIT):
        make_post(owner=bucky, likers=[fan])
    posts, full_count = count_queries()

    assert preview['content'] == 'a' * 100 + '...'
    assert preview['cover_image']['id'] == image.pk
    assert preview['owner'] == {
        'avatar': None,
        'avatar_thumbnail': None,
        'id': bucky.pk,
        'username': 'bucky',
    }
    assert len(posts) == POPULAR_POSTS_LIMIT
    assert posts[0]['cover_image'] is None
    assert full_count == single_count


def test_popular_posts_report_the_current_viewers_like(api_client, authenticated_api_client, bucky, dmitry):
    liked = make_post(owner=dmitry, likers=[bucky])
    unliked = make_post(owner=bucky, likers=[dmitry])

    def liked_by_id(client):
        response = client.get(URL)
        assert response.status_code == 200
        return {post['id']: post['is_liked'] for post in response.data}

    assert liked_by_id(api_client) == {liked.pk: False, unliked.pk: False}
    assert liked_by_id(authenticated_api_client) == {liked.pk: True, unliked.pk: False}
    PostLike.objects.create(post=unliked, user=bucky)
    assert liked_by_id(authenticated_api_client)[unliked.pk] is True
    PostLike.objects.filter(post=unliked, user=bucky).delete()
    assert liked_by_id(authenticated_api_client)[unliked.pk] is False
    api_client.force_authenticate(dmitry)
    assert liked_by_id(api_client) == {liked.pk: False, unliked.pk: True}


def test_authenticated_popular_previews_do_not_query_likes_per_post(authenticated_api_client, bucky, dmitry):
    def count_queries():
        with CaptureQueriesContext(connection) as queries:
            response = authenticated_api_client.get(URL)
        assert all(post['is_liked'] for post in response.data)
        return len(queries)

    make_post(owner=dmitry, likers=[bucky])
    single_count = count_queries()
    for _ in range(POPULAR_POSTS_LIMIT):
        make_post(owner=dmitry, likers=[bucky])
    assert count_queries() == single_count
