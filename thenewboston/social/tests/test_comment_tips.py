import pytest
from model_bakery import baker

from thenewboston.social.models import Post


@pytest.mark.django_db
class TestCommentTips:
    def test_author_cannot_tip_their_own_post(self, authenticated_api_client, bucky_tnb_wallet):
        post = baker.make(Post, owner=bucky_tnb_wallet.owner)
        balance = bucky_tnb_wallet.balance

        response = authenticated_api_client.post(
            '/api/comments',
            {'post': post.pk, 'content': 'Tip', 'price_amount': 5, 'price_currency': bucky_tnb_wallet.currency_id},
            format='json',
        )

        bucky_tnb_wallet.refresh_from_db()
        assert bucky_tnb_wallet.balance == balance
        assert response.status_code == 400
        assert response.data['non_field_errors'][0]['message'] == 'You cannot tip your own post.'
        assert not post.comments.exists()

    @pytest.mark.parametrize('tip_fields', [{}, {'price_amount': None, 'price_currency': None}])
    def test_author_can_comment_without_a_tip(self, authenticated_api_client, bucky, tip_fields):
        post = baker.make(Post, owner=bucky)

        response = authenticated_api_client.post(
            '/api/comments', {'post': post.pk, 'content': 'Update', **tip_fields}, format='json'
        )

        assert response.status_code == 201
        assert post.comments.get().price_amount is None

    def test_reader_can_tip_the_author(self, authenticated_api_client, bucky_tnb_wallet, dmitry_tnb_wallet):
        post = baker.make(Post, owner=dmitry_tnb_wallet.owner)
        reader_balance = bucky_tnb_wallet.balance
        author_balance = dmitry_tnb_wallet.balance

        response = authenticated_api_client.post(
            '/api/comments',
            {'post': post.pk, 'content': 'Thanks', 'price_amount': 5, 'price_currency': bucky_tnb_wallet.currency_id},
            format='json',
        )

        assert response.status_code == 201
        assert post.comments.get().price_amount == 5
        bucky_tnb_wallet.refresh_from_db()
        dmitry_tnb_wallet.refresh_from_db()
        assert bucky_tnb_wallet.balance == reader_balance - 5
        assert dmitry_tnb_wallet.balance == author_balance + 5
