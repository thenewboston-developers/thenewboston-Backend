import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from model_bakery import baker

from thenewboston.direct_messages.services import new_conversation
from thenewboston.exchange.models import AssetPair, ExchangeOrder, Trade
from thenewboston.exchange.models.exchange_order import ExchangeOrderSide
from thenewboston.wallets.models.wire import WireType

URL = '/api/wallet-activity'


def make_orders(asset_pair, buyer, seller):
    # Only the stored orders matter here, the reservation of their coins is tested with the orders
    return ExchangeOrder.objects.bulk_create(
        [
            ExchangeOrder(owner=owner, asset_pair=asset_pair, side=side, quantity=1000, price=1)
            for owner, side in ((buyer, ExchangeOrderSide.BUY), (seller, ExchangeOrderSide.SELL))
        ]
    )


def make_trade(asset_pair, *, buyer, seller, price, quantity, created_date):
    buy_order, sell_order = make_orders(asset_pair, buyer, seller)
    return Trade.objects.bulk_create(
        [
            Trade(
                buy_order=buy_order,
                sell_order=sell_order,
                created_date=created_date,
                price=price,
                filled_quantity=quantity,
                overpayment_amount=0,
            )
        ]
    )[0]


def make_wire(owner, currency, wire_type, amount):
    return baker.make(
        'wallets.Wire',
        amount=amount,
        currency=currency,
        id=uuid.uuid4(),
        owner=owner,
        transaction_fee=1,
        wire_type=wire_type,
    )


def make_dm_receipt(sender, recipient, currency):
    conversation = new_conversation(sender, recipient)
    conversation.save()
    return baker.make(
        'direct_messages.DirectMessage',
        client_id=uuid.uuid4(),
        content='Private note',
        conversation=conversation,
        price_amount=15,
        price_currency=currency,
        sender=sender,
    )


def make_history(bucky, other, moon, tnb_currency):
    """Everything that can change what bucky has of MOON and of TNB, the returned keys are oldest first."""
    now = timezone.now()
    moon_pair = AssetPair.objects.create(primary_currency=moon, secondary_currency=tnb_currency)
    keys = []

    def at(index):
        return now - timedelta(hours=100 - index)

    mint = baker.make('currencies.Mint', amount=500, currency=moon, owner=bucky)
    mint.created_date = at(0)
    mint.save(update_fields=['created_date'])
    keys.append((f'mint-{mint.pk}', 'mint', 500, None))

    post = baker.make('social.Post', owner=bucky, recipient=other, price_amount=30, price_currency=moon)
    post.created_date = at(1)
    post.save(update_fields=['created_date'])
    keys.append((f'post-sent-{post.pk}', 'transfer', -30, None))

    post = baker.make('social.Post', owner=other, recipient=bucky, price_amount=4, price_currency=moon)
    post.created_date = at(2)
    post.save(update_fields=['created_date'])
    keys.append((f'post-received-{post.pk}', 'transfer', 4, None))

    comment = baker.make(
        'social.Comment',
        owner=bucky,
        post=baker.make('social.Post', owner=other),
        price_amount=2,
        price_currency=moon,
    )
    comment.created_date = at(3)
    comment.save(update_fields=['created_date'])
    keys.append((f'comment-sent-{comment.pk}', 'transfer', -2, None))

    comment = baker.make(
        'social.Comment',
        owner=other,
        post=baker.make('social.Post', owner=bucky),
        price_amount=8,
        price_currency=moon,
    )
    comment.created_date = at(4)
    comment.save(update_fields=['created_date'])
    keys.append((f'comment-received-{comment.pk}', 'transfer', 8, None))

    # bucky sells 10 MOON for 7 TNB each, then buys 3 MOON for 9 TNB each
    trade = make_trade(moon_pair, buyer=other, seller=bucky, price=7, quantity=10, created_date=at(5))
    keys.append((f'trade-sold-{trade.pk}', 'trade', -10, 70))
    trade = make_trade(moon_pair, buyer=bucky, seller=other, price=9, quantity=3, created_date=at(6))
    keys.append((f'trade-bought-{trade.pk}', 'trade', 3, -27))

    # The trades of other members and the records of other currencies never appear
    make_trade(moon_pair, buyer=other, seller=other, price=1, quantity=1, created_date=at(7))
    baker.make('currencies.Mint', amount=1, currency=moon, owner=other)
    baker.make(
        'social.Post', owner=bucky, recipient=other, price_amount=1, price_currency=baker.make('currencies.Currency')
    )

    return keys


@pytest.mark.django_db
def test_wallet_activity_lists_everything_that_changed_the_balance(api_client, authenticated_api_client, bucky, dmitry):
    tnb_currency = baker.make('currencies.Currency', domain=None, logo=None, ticker='TNB')
    moon = baker.make('currencies.Currency', domain=None, logo=None, ticker='MOON')
    keys = make_history(bucky, dmitry, moon, tnb_currency)

    response = authenticated_api_client.get(URL, {'currency': moon.id})
    assert response.status_code == 200
    data = response.json()
    assert (data['count'], data['next'], data['previous']) == (7, None, None)
    # Newest first
    assert [(item['id'], item['kind'], item['amount']) for item in data['results']] == [
        (key, kind, amount) for key, kind, amount, _ in reversed(keys)
    ]
    assert {item['currency'] for item in data['results']} == {moon.id}

    items = {item['id']: item for item in data['results']}
    sold = items[keys[5][0]]
    assert sold['trade'] == {
        'price': 7,
        'primary_currency': {'id': moon.id, 'logo': None, 'ticker': 'MOON'},
        'quantity': 10,
        'secondary_currency': {'id': tnb_currency.id, 'logo': None, 'ticker': 'TNB'},
        'side': 'sell',
    }
    assert (sold['counterparty'], sold['post_id'], sold['comment_id'], sold['content']) == (None, None, None, None)
    assert items[keys[6][0]]['trade']['side'] == 'buy'

    sent_comment = items[keys[3][0]]
    assert sent_comment['counterparty']['id'] == dmitry.id
    assert sent_comment['comment_id'] is not None and sent_comment['post_id'] is not None
    assert sent_comment['trade'] is None
    received_post = items[keys[2][0]]
    assert (received_post['counterparty']['id'], received_post['comment_id']) == (dmitry.id, None)

    # The same trades from the side of the currency they were paid in
    response = authenticated_api_client.get(URL, {'currency': tnb_currency.id})
    assert response.status_code == 200
    assert [(item['id'], item['amount']) for item in response.json()['results']] == [
        (keys[6][0], -27),
        (keys[5][0], 70),
    ]

    assert api_client.get(URL, {'currency': moon.id}).status_code == 401


@pytest.mark.django_db
@pytest.mark.parametrize(
    'direction, is_expected', [('in', lambda amount: amount > 0), ('out', lambda amount: amount < 0)]
)
def test_wallet_activity_direction_filter(authenticated_api_client, bucky, dmitry, direction, is_expected):
    tnb_currency = baker.make('currencies.Currency', domain=None, logo=None, ticker='TNB')
    moon = baker.make('currencies.Currency', domain=None, logo=None, ticker='MOON')
    keys = make_history(bucky, dmitry, moon, tnb_currency)

    response = authenticated_api_client.get(URL, {'currency': moon.id, 'direction': direction})
    assert response.status_code == 200
    data = response.json()
    expected = [(key, amount) for key, _, amount, _ in reversed(keys) if is_expected(amount)]
    assert data['count'] == len(expected)
    assert [(item['id'], item['amount']) for item in data['results']] == expected

    response = authenticated_api_client.get(URL, {'currency': tnb_currency.id, 'direction': direction})
    expected = [(key, amount) for key, _, _, amount in reversed(keys) if amount is not None and is_expected(amount)]
    assert [(item['id'], item['amount']) for item in response.json()['results']] == expected


@pytest.mark.django_db
def test_wallet_activity_only_lists_the_members_dm_receipts_without_notes(authenticated_api_client, bucky, dmitry):
    currency = baker.make('currencies.Currency')
    other = baker.make('users.User')
    sent = make_dm_receipt(bucky, dmitry, currency)
    received = make_dm_receipt(other, bucky, currency)
    make_dm_receipt(dmitry, other, currency)
    make_dm_receipt(bucky, baker.make('users.User'), baker.make('currencies.Currency'))

    for direction, expected in [
        (None, [(received.pk, 15, other.pk), (sent.pk, -15, dmitry.pk)]),
        ('in', [(received.pk, 15, other.pk)]),
        ('out', [(sent.pk, -15, dmitry.pk)]),
    ]:
        params = {'currency': currency.pk}
        if direction:
            params['direction'] = direction
        response = authenticated_api_client.get(URL, params)
        assert response.status_code == 200
        rows = response.json()['results']
        assert [(row['direct_message_id'], row['amount'], row['counterparty']['id']) for row in rows] == expected
        for row in rows:
            assert row['id'] == f'direct-message-{row["direct_message_id"]}'
            assert row['kind'] == 'transfer'
            assert row['post_id'] is row['comment_id'] is row['content'] is None


@pytest.mark.django_db
def test_wallet_activity_lists_wires(authenticated_api_client, bucky, dmitry):
    currency = baker.make('currencies.Currency', domain='moon.example', logo=None, ticker='MOON')
    deposit = make_wire(bucky, currency, WireType.DEPOSIT, 40)
    withdrawal = make_wire(bucky, currency, WireType.WITHDRAW, 9)
    make_wire(dmitry, currency, WireType.DEPOSIT, 5)

    response = authenticated_api_client.get(URL, {'currency': currency.id})
    assert response.status_code == 200
    # A withdrawal takes the fee of the network out of the wallet too
    assert {(item['id'], item['kind'], item['amount']) for item in response.json()['results']} == {
        (f'wire-{deposit.pk}', 'deposit', 40),
        (f'wire-{withdrawal.pk}', 'withdrawal', -10),
    }

    response = authenticated_api_client.get(URL, {'currency': currency.id, 'direction': 'out'})
    assert [item['kind'] for item in response.json()['results']] == ['withdrawal']


@pytest.mark.django_db
def test_wallet_activity_pages_do_not_repeat_or_lose_records(authenticated_api_client, bucky, dmitry):
    tnb_currency = baker.make('currencies.Currency', domain=None, logo=None, ticker='TNB')
    moon = baker.make('currencies.Currency', domain=None, logo=None, ticker='MOON')
    keys = make_history(bucky, dmitry, moon, tnb_currency)

    ids = []
    for page, has_next, has_previous in ((1, True, False), (2, True, True), (3, True, True), (4, False, True)):
        response = authenticated_api_client.get(URL, {'currency': moon.id, 'page': page, 'page_size': 2})
        assert response.status_code == 200
        data = response.json()
        assert data['count'] == 7
        assert (data['next'] is not None, data['previous'] is not None) == (has_next, has_previous)
        ids += [item['id'] for item in data['results']]

    assert ids == [key for key, _, _, _ in reversed(keys)]
    assert 'page=3' in data['previous']

    assert authenticated_api_client.get(URL, {'currency': moon.id, 'page': 5, 'page_size': 2}).status_code == 404
    assert authenticated_api_client.get(URL, {'currency': moon.id, 'page': 'last'}).status_code == 404


@pytest.mark.django_db
def test_wallet_activity_requires_a_known_currency_and_direction(authenticated_api_client):
    currency = baker.make('currencies.Currency')

    assert authenticated_api_client.get(URL).status_code == 400
    assert authenticated_api_client.get(URL, {'currency': currency.id + 1}).status_code == 400
    response = authenticated_api_client.get(URL, {'currency': currency.id, 'direction': 'sideways'})
    assert response.status_code == 400
    # A member with no history gets an empty first page
    response = authenticated_api_client.get(URL, {'currency': currency.id})
    assert response.json() == {'count': 0, 'next': None, 'previous': None, 'results': []}


@pytest.mark.django_db
@pytest.mark.parametrize('copies', [1, 3])
def test_wallet_activity_has_constant_query_count(authenticated_api_client, bucky, django_assert_num_queries, copies):
    tnb_currency = baker.make('currencies.Currency', domain=None, logo=None, ticker='TNB')
    moon = baker.make('currencies.Currency', domain=None, logo=None, ticker='MOON')
    moon_pair = AssetPair.objects.create(primary_currency=moon, secondary_currency=tnb_currency)
    now = timezone.now()
    for index in range(copies):
        other = baker.make('users.User')
        baker.make('connect_five.ConnectFiveStats', user=other, elo=1200 + index)
        make_dm_receipt(other, bucky, moon)
        baker.make('currencies.Mint', amount=500, currency=moon, owner=bucky)
        baker.make('social.Post', owner=bucky, recipient=other, price_amount=30, price_currency=moon)
        baker.make('social.Post', owner=other, recipient=bucky, price_amount=4, price_currency=moon)
        baker.make(
            'social.Comment',
            owner=bucky,
            post=baker.make('social.Post', owner=other),
            price_amount=2,
            price_currency=moon,
        )
        baker.make(
            'social.Comment',
            owner=other,
            post=baker.make('social.Post', owner=bucky),
            price_amount=8,
            price_currency=moon,
        )
        make_trade(moon_pair, buyer=other, seller=bucky, price=7, quantity=10, created_date=now)
        make_trade(moon_pair, buyer=bucky, seller=other, price=9, quantity=3, created_date=now)

    # Request savepoints, the currency, then two queries for each of the eight kinds of records that exist here
    # (their order and their details) and one for the wires, of which there are none
    with django_assert_num_queries(2 + 1 + 8 * 2 + 1):
        response = authenticated_api_client.get(URL, {'currency': moon.id, 'page_size': 100})

    assert response.status_code == 200
    data = response.json()
    assert data['count'] == copies * 8
    assert len(data['results']) == copies * 8
    assert all(item['counterparty']['connect_five_elo'] for item in data['results'] if item['kind'] == 'transfer')
