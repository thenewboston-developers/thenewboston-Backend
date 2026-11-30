from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from model_bakery import baker

from thenewboston.social.models import Follower, Post, PostLike

User = get_user_model()


def like(post, user, created_date=None):
    post_like = baker.make(PostLike, post=post, user=user)
    if created_date:
        PostLike.objects.filter(pk=post_like.pk).update(created_date=created_date)
    return post_like


@pytest.mark.django_db
class TestPostLikes:
    def test_likes_say_whether_the_viewer_follows_each_user(self, authenticated_api_client, bucky, dmitry):
        post = baker.make(Post, owner=dmitry)
        followed, stranger = baker.make(User, _quantity=2)
        baker.make(Follower, follower=bucky, following=followed)
        # Being followed by someone is not following them
        baker.make(Follower, follower=stranger, following=bucky)
        for user in (followed, stranger, bucky):
            like(post, user)

        response = authenticated_api_client.get(f'/api/post-likes?post={post.pk}')

        assert response.status_code == 200
        assert response.data['count'] == 3
        assert {row['user']['id']: row['self_following'] for row in response.data['results']} == {
            followed.pk: True,
            stranger.pk: False,
            bucky.pk: False,
        }

    def test_signed_out_visitors_follow_nobody(self, api_client, bucky, dmitry):
        post = baker.make(Post, owner=dmitry)
        baker.make(Follower, follower=dmitry, following=bucky)
        like(post, bucky)

        response = api_client.get(f'/api/post-likes?post={post.pk}')

        assert response.status_code == 200
        assert [row['self_following'] for row in response.data['results']] == [False]

    def test_likes_are_listed_newest_first_and_pages_do_not_overlap(self, authenticated_api_client, dmitry):
        post = baker.make(Post, owner=dmitry)
        same_moment = timezone.now() - timedelta(days=1)
        tied = [like(post, user, created_date=same_moment) for user in baker.make(User, _quantity=4)]
        newest = like(post, baker.make(User))

        ids = []
        for page in (1, 2, 3):
            response = authenticated_api_client.get(f'/api/post-likes?post={post.pk}&page_size=2&page={page}')
            assert response.status_code == 200
            ids += [row['id'] for row in response.data['results']]

        assert ids == [newest.pk, *sorted((post_like.pk for post_like in tied), reverse=True)]

    def test_liking_a_post_returns_the_like(self, authenticated_api_client, bucky, dmitry):
        post = baker.make(Post, owner=bucky)

        response = authenticated_api_client.post(f'/api/posts/{post.pk}/like')

        assert response.status_code == 201
        assert response.data['user']['id'] == bucky.pk
        assert response.data['self_following'] is False
