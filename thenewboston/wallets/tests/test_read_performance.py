from uuid import uuid4

import pytest
from model_bakery import baker

from thenewboston.direct_messages.services import new_conversation


@pytest.mark.django_db
@pytest.mark.parametrize('row_count', [1, 4])
@pytest.mark.parametrize('endpoint', ['wallets', 'user-wallets'])
def test_wallet_lists_have_constant_query_counts(
    authenticated_api_client, bucky, django_assert_num_queries, endpoint, row_count
):
    expected_wallets = {}
    for index in range(row_count):
        currency_owner = baker.make('users.User')
        elo = 1200 + index if index % 2 == 0 else None
        if elo is not None:
            baker.make('connect_five.ConnectFiveStats', user=currency_owner, elo=elo)
        currency = baker.make('currencies.Currency', owner=currency_owner)
        wallet = baker.make('wallets.Wallet', currency=currency, owner=bucky, balance=100 + index)
        baker.make('wallets.Wallet', currency=currency, owner=currency_owner, balance=200 + index)
        expected_wallets[wallet.id] = (currency.id, currency_owner.id, elo, wallet.balance)

    url = '/api/wallets' if endpoint == 'wallets' else f'/api/user-wallets/{bucky.id}'
    # Request savepoints and results, plus pagination count or the requested user lookup. The wallets of a member
    # read their currencies, with the figures of each, in one more query.
    with django_assert_num_queries(4 if endpoint == 'wallets' else 5):
        response = authenticated_api_client.get(url)

    assert response.status_code == 200
    data = response.json()
    rows = data['results'] if endpoint == 'wallets' else data
    assert len(rows) == row_count
    assert {
        row['id']: (
            row['currency']['id'],
            row['currency']['owner']['id'],
            row['currency']['owner']['connect_five_elo'],
            row['balance'],
        )
        for row in rows
    } == expected_wallets
    if endpoint == 'wallets':
        assert data['count'] == row_count
        assert all(row['owner'] == bucky.id for row in rows)
    else:
        assert all(row['rank'] == 2 and row['total_users'] == 2 and not row['is_owner'] for row in rows)


@pytest.mark.django_db
@pytest.mark.parametrize('row_count', [1, 4])
def test_transfer_list_has_constant_query_count(authenticated_api_client, bucky, django_assert_num_queries, row_count):
    currency = baker.make('currencies.Currency')
    expected_transfers = {}
    transfer_types = ('sent_post', 'received_post', 'sent_comment', 'received_comment', 'sent_dm', 'received_dm')
    for index in range(row_count):
        for transfer_type in transfer_types:
            counterparty = baker.make('users.User')
            elo = 1200 + index if index % 2 == 0 else None
            if elo is not None:
                baker.make('connect_five.ConnectFiveStats', user=counterparty, elo=elo)

            is_sent = transfer_type.startswith('sent')
            if transfer_type.endswith('dm'):
                conversation = new_conversation(bucky, counterparty)
                conversation.save()
                message = baker.make(
                    'direct_messages.DirectMessage',
                    client_id=uuid4(),
                    conversation=conversation,
                    sender=bucky if is_sent else counterparty,
                    price_amount=10,
                    price_currency=currency,
                )
                key = (None, None, message.id)
            elif transfer_type.endswith('post'):
                post = baker.make(
                    'social.Post',
                    owner=bucky if is_sent else counterparty,
                    recipient=counterparty if is_sent else bucky,
                    price_amount=10,
                    price_currency=currency,
                )
                key = (post.id, None, None)
            else:
                post = baker.make('social.Post', owner=counterparty if is_sent else bucky)
                comment = baker.make(
                    'social.Comment',
                    owner=bucky if is_sent else counterparty,
                    post=post,
                    price_amount=10,
                    price_currency=currency,
                )
                key = (post.id, comment.id, None)

            expected_transfers[key] = (counterparty.id, elo, -10 if is_sent else 10)

    # Request savepoints plus one query each for posts, sent comments, received comments and DMs.
    with django_assert_num_queries(6):
        response = authenticated_api_client.get('/api/transfers', {'currency': currency.id, 'page_size': 100})

    assert response.status_code == 200
    data = response.json()
    assert data['count'] == len(transfer_types) * row_count
    assert len(data['results']) == data['count']
    assert {
        (row['post_id'], row['comment_id'], row.get('direct_message_id')): (
            row['counterparty']['id'],
            row['counterparty']['connect_five_elo'],
            row['amount'],
        )
        for row in data['results']
    } == expected_transfers
    assert all(row['currency'] == currency.id for row in data['results'])
