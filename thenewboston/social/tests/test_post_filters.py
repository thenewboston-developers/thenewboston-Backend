import pytest
from model_bakery import baker

from thenewboston.social.models import Comment, Post, PostImage


@pytest.fixture
def feed_posts(bucky, dmitry, tnb_currency):
    regular = baker.make(Post, owner=bucky, content='A regular post')
    transfer = baker.make(
        Post, owner=bucky, recipient=dmitry, price_amount=5, price_currency=tnb_currency, content='Sending coins'
    )
    tipped = baker.make(Post, owner=dmitry, content='A post with a tip')
    baker.make(Comment, post=tipped, owner=bucky, price_amount=3, price_currency=tnb_currency)
    # A transfer stays a transfer even if its currency has been deleted (SET_NULL).
    transfer_without_currency = baker.make(Post, owner=dmitry, recipient=bucky, price_amount=7, price_currency=None)
    return regular, transfer, tipped, transfer_without_currency


@pytest.mark.django_db
class TestPostFilters:
    @pytest.mark.parametrize('authenticated', [False, True])
    @pytest.mark.parametrize(
        'is_transfer, expected_indexes', [(None, [3, 2, 1, 0]), ('false', [2, 0]), ('true', [3, 1])]
    )
    def test_transfer_filter(self, api_client, bucky, feed_posts, authenticated, is_transfer, expected_indexes):
        if authenticated:
            api_client.force_authenticate(bucky)
        params = {} if is_transfer is None else {'is_transfer': is_transfer}

        response = api_client.get('/api/posts', params)

        assert response.status_code == 200
        assert response.data['count'] == len(expected_indexes)
        assert [post['id'] for post in response.data['results']] == [feed_posts[index].id for index in expected_indexes]
        if is_transfer == 'false':
            assert response.data['results'][0]['tip_amounts'][0]['total_amount'] == 3

    def test_regular_posts_are_filtered_before_pagination(self, api_client, feed_posts):
        regular, _, tipped, _ = feed_posts

        first = api_client.get('/api/posts', {'is_transfer': 'false', 'page_size': 1})

        assert first.status_code == 200
        assert first.data['count'] == 2
        assert [post['id'] for post in first.data['results']] == [tipped.id]
        assert first.data['previous'] is None
        assert 'is_transfer=false' in first.data['next']

        second = api_client.get(first.data['next'])

        assert second.status_code == 200
        assert second.data['count'] == 2
        assert [post['id'] for post in second.data['results']] == [regular.id]
        assert second.data['next'] is None

    def test_feed_loads_history_and_catches_up_without_gaps_or_transfers(self, api_client, feed_posts, bucky):
        regular, _, tipped, _ = feed_posts
        newer = baker.make(Post, owner=bucky, content='Newer')
        newest = baker.make(Post, owner=bucky, content='Newest')

        def get_page(**cursor):
            response = api_client.get('/api/posts', {'is_transfer': 'false', 'page_size': 1, **cursor})
            assert response.status_code == 200
            return [post['id'] for post in response.data['results']]

        assert get_page(before_id=newer.id) == [tipped.id]
        assert get_page(before_id=tipped.id) == [regular.id]
        assert get_page(after_id=tipped.id) == [newer.id]
        assert get_page(after_id=newer.id) == [newest.id]
        assert get_page(after_id=newest.id) == []
        assert get_page(after_id=0) == [regular.id]

    @pytest.mark.parametrize('filter_name', ['owner', 'user'])
    def test_profile_filters_keep_transfers_unless_explicitly_excluded(
        self, api_client, bucky, feed_posts, filter_name
    ):
        regular, transfer, _, transfer_without_currency = feed_posts
        expected = [transfer.id, regular.id]
        if filter_name == 'user':
            expected.insert(0, transfer_without_currency.id)

        response = api_client.get('/api/posts', {filter_name: bucky.id})

        assert response.status_code == 200
        assert [post['id'] for post in response.data['results']] == expected

        filtered = api_client.get('/api/posts', {filter_name: bucky.id, 'is_transfer': 'false'})

        assert filtered.status_code == 200
        assert [post['id'] for post in filtered.data['results']] == [regular.id]

    def test_image_filter_can_be_combined_with_transfer_filter(self, api_client, bucky, feed_posts):
        regular, transfer, _, _ = feed_posts
        for post in (regular, transfer):
            baker.make(PostImage, post=post, owner=bucky, image='post-images/photo.png')

        response = api_client.get('/api/posts', {'has_image': 'true', 'is_transfer': 'false'})

        assert response.status_code == 200
        assert [post['id'] for post in response.data['results']] == [regular.id]

    def test_transfer_details_remain_available(self, api_client, feed_posts):
        _, transfer, _, _ = feed_posts

        response = api_client.get(f'/api/posts/{transfer.id}')

        assert response.status_code == 200
        assert response.data['id'] == transfer.id
        assert response.data['recipient']['id'] == transfer.recipient_id
        assert response.data['price_amount'] == 5
