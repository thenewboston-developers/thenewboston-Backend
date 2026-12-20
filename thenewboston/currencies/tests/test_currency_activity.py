import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from model_bakery import baker

from thenewboston.direct_messages.services import new_conversation
from thenewboston.exchange.models import AssetPair, ExchangeOrder, Trade
from thenewboston.exchange.models.exchange_order import ExchangeOrderSide

from ..views import currency_activity

URL = '/api/currency-activity'
CURRENCY_URL = '/api/currencies'


def make_trade(asset_pair, *, buyer, seller, price, quantity, created_date, buyer_came_last=True):
    # Only the stored orders matter here, the reservation of their coins is tested with the orders
    sides = [(seller, ExchangeOrderSide.SELL), (buyer, ExchangeOrderSide.BUY)]
    if not buyer_came_last:
        sides.reverse()

    orders = {}
    for index, (owner, side) in enumerate(sides):
        order = ExchangeOrder.objects.bulk_create(
            [ExchangeOrder(owner=owner, asset_pair=asset_pair, side=side, quantity=1000, price=price)]
        )[0]
        ExchangeOrder.objects.filter(pk=order.pk).update(created_date=created_date - timedelta(minutes=2 - index))
        orders[side] = order

    return Trade.objects.bulk_create(
        [
            Trade(
                buy_order=orders[ExchangeOrderSide.BUY],
                sell_order=orders[ExchangeOrderSide.SELL],
                created_date=created_date,
                price=price,
                filled_quantity=quantity,
                overpayment_amount=0,
            )
        ]
    )[0]


def set_date(record, created_date):
    record.created_date = created_date
    record.save(update_fields=['created_date'])
    return record


def make_history(bucky, dmitry, moon, tnb_currency):
    """Everything that happens with MOON in public, the returned lines are oldest first."""
    now = timezone.now()
    moon_pair = AssetPair.objects.create(primary_currency=moon, secondary_currency=tnb_currency)
    lines = []

    def at(index):
        return now - timedelta(hours=100 - index)

    mint = set_date(baker.make('currencies.Mint', amount=500, currency=moon, owner=bucky), at(0))
    lines.append((f'mint-{mint.pk}', 'mint', 500, None, bucky.pk))

    post = baker.make(
        'social.Post', content='Thanks!', owner=bucky, recipient=dmitry, price_amount=30, price_currency=moon
    )
    set_date(post, at(1))
    lines.append((f'post-{post.pk}', 'transfer', 30, bucky.pk, dmitry.pk))

    comment = baker.make(
        'social.Comment',
        content='Great post',
        owner=dmitry,
        post=baker.make('social.Post', owner=bucky),
        price_amount=8,
        price_currency=moon,
    )
    set_date(comment, at(2))
    lines.append((f'comment-{comment.pk}', 'transfer', 8, dmitry.pk, bucky.pk))

    # dmitry accepts an offer of bucky to sell, then bucky accepts an offer of dmitry to buy
    trade = make_trade(moon_pair, buyer=dmitry, seller=bucky, price=7, quantity=10, created_date=at(3))
    lines.append((f'trade-{trade.pk}', 'trade', 10, bucky.pk, dmitry.pk))
    trade = make_trade(
        moon_pair, buyer=dmitry, seller=bucky, price=9, quantity=3, created_date=at(4), buyer_came_last=False
    )
    lines.append((f'trade-{trade.pk}', 'trade', 3, bucky.pk, dmitry.pk))

    # What is said in private, what never moved a coin and what belongs to another currency stays out
    conversation = new_conversation(bucky, dmitry)
    conversation.save()
    baker.make(
        'direct_messages.DirectMessage',
        client_id=uuid.uuid4(),
        conversation=conversation,
        price_amount=15,
        price_currency=moon,
        sender=bucky,
    )
    baker.make('social.Post', owner=bucky, recipient=None, price_amount=1, price_currency=moon)
    baker.make('social.Post', owner=bucky, recipient=bucky, price_amount=1, price_currency=moon)
    baker.make(
        'social.Comment', owner=bucky, post=baker.make('social.Post', owner=bucky), price_amount=1, price_currency=moon
    )
    other = baker.make('currencies.Currency')
    baker.make('currencies.Mint', amount=1, currency=other, owner=bucky)
    baker.make('social.Post', owner=bucky, recipient=dmitry, price_amount=1, price_currency=other)
    other_pair = AssetPair.objects.create(primary_currency=other, secondary_currency=moon)
    make_trade(other_pair, buyer=dmitry, seller=bucky, price=2, quantity=5, created_date=at(5))

    return lines


@pytest.fixture
def moon(db):
    return baker.make('currencies.Currency', domain=None, logo=None, ticker='MOON')


@pytest.fixture
def tnb(db):
    return baker.make('currencies.Currency', domain=None, logo=None, ticker='TNB')


@pytest.mark.django_db
def test_currency_activity_lists_what_happens_with_a_currency_in_public(api_client, bucky, dmitry, moon, tnb):
    lines = make_history(bucky, dmitry, moon, tnb)

    # A visitor reads it too
    response = api_client.get(URL, {'currency': moon.id})

    assert response.status_code == 200
    data = response.json()
    assert (data['count'], data['next'], data['previous']) == (5, None, None)
    assert data['kind_counts'] == {'mint': 1, 'trade': 2, 'transfer': 2}
    # Newest first
    assert [
        (item['id'], item['kind'], item['amount'], item['sender'] and item['sender']['id'], item['recipient']['id'])
        for item in data['results']
    ] == list(reversed(lines))

    items = {item['id']: item for item in data['results']}
    assert items[lines[0][0]] == {
        'amount': 500,
        'comment_id': None,
        'content': None,
        'id': lines[0][0],
        'kind': 'mint',
        'post_id': None,
        'price': None,
        'price_currency': None,
        'recipient': {'avatar': None, 'avatar_thumbnail': None, 'id': bucky.pk, 'username': 'bucky'},
        'sender': None,
        'side': None,
        'timestamp': items[lines[0][0]]['timestamp'],
    }

    sent = items[lines[1][0]]
    assert (sent['content'], sent['comment_id'], sent['price']) == ('Thanks!', None, None)
    assert sent['post_id'] == int(lines[1][0].split('-')[1])
    tip = items[lines[2][0]]
    assert (tip['content'], tip['comment_id']) == ('Great post', int(lines[2][0].split('-')[1]))
    assert tip['post_id'] is not None

    # The member whose order came later is the one who traded
    bought = items[lines[3][0]]
    assert (bought['price'], bought['side']) == (7, 'buy')
    assert bought['price_currency'] == {'id': tnb.id, 'logo': None, 'ticker': 'TNB'}
    assert (bought['sender']['username'], bought['recipient']['username']) == ('bucky', 'dmitry')
    assert items[lines[4][0]]['side'] == 'sell'


@pytest.mark.django_db
@pytest.mark.parametrize('kind', ['mint', 'trade', 'transfer'])
def test_currency_activity_kind_filter(api_client, bucky, dmitry, moon, tnb, kind):
    lines = make_history(bucky, dmitry, moon, tnb)

    response = api_client.get(URL, {'currency': moon.id, 'kind': kind})

    assert response.status_code == 200
    data = response.json()
    expected = [line[0] for line in reversed(lines) if line[1] == kind]
    assert data['count'] == len(expected)
    assert [item['id'] for item in data['results']] == expected
    # The other kinds are still counted, which is what the filter of a page is labelled with
    assert data['kind_counts'] == {'mint': 1, 'trade': 2, 'transfer': 2}


@pytest.mark.django_db
def test_currency_activity_pages_do_not_repeat_or_lose_records(api_client, bucky, dmitry, moon, tnb):
    lines = make_history(bucky, dmitry, moon, tnb)

    ids = []
    for page, has_next, has_previous in ((1, True, False), (2, True, True), (3, False, True)):
        response = api_client.get(URL, {'currency': moon.id, 'page': page, 'page_size': 2})
        assert response.status_code == 200
        data = response.json()
        assert data['count'] == 5
        assert (data['next'] is not None, data['previous'] is not None) == (has_next, has_previous)
        ids += [item['id'] for item in data['results']]

    assert ids == [line[0] for line in reversed(lines)]
    assert api_client.get(URL, {'currency': moon.id, 'page': 4, 'page_size': 2}).status_code == 404


@pytest.mark.django_db
def test_currency_activity_of_a_currency_nothing_happened_with(api_client, moon):
    response = api_client.get(URL, {'currency': moon.id})

    assert response.status_code == 200
    assert response.json() == {
        'count': 0,
        'kind_counts': {'mint': 0, 'trade': 0, 'transfer': 0},
        'next': None,
        'previous': None,
        'results': [],
    }


@pytest.mark.django_db
def test_currency_activity_quotes_the_start_of_a_long_post(api_client, bucky, dmitry, moon, monkeypatch):
    monkeypatch.setattr(currency_activity, 'MAX_CONTENT_LENGTH', 10)
    baker.make('social.Post', content='A' * 11, owner=bucky, recipient=dmitry, price_amount=1, price_currency=moon)

    response = api_client.get(URL, {'currency': moon.id})

    assert [item['content'] for item in response.json()['results']] == ['A' * 10 + '...']


@pytest.mark.django_db
@pytest.mark.parametrize('record_count', [1, 4])
def test_currency_activity_has_a_constant_query_count(
    api_client, bucky, dmitry, django_assert_num_queries, moon, tnb, record_count
):
    moon_pair = AssetPair.objects.create(primary_currency=moon, secondary_currency=tnb)
    now = timezone.now()
    for index in range(record_count):
        members = (bucky, baker.make('users.User'))
        baker.make('currencies.Mint', amount=1, currency=moon, owner=members[1])
        baker.make('social.Post', owner=members[0], recipient=members[1], price_amount=1, price_currency=moon)
        baker.make(
            'social.Comment',
            owner=members[1],
            post=baker.make('social.Post', owner=members[0]),
            price_amount=1,
            price_currency=moon,
        )
        make_trade(
            moon_pair, buyer=members[1], seller=dmitry, price=1, quantity=1, created_date=now - timedelta(hours=index)
        )

    # Request savepoints, the currency, then the keys and the records of each of the four kinds of record
    with django_assert_num_queries(11):
        response = api_client.get(URL, {'currency': moon.id})

    assert response.status_code == 200
    assert response.json()['count'] == record_count * 4

    # A filter reads the records of its kind and counts the others
    with django_assert_num_queries(8):
        response = api_client.get(URL, {'currency': moon.id, 'kind': 'trade'})

    assert response.json()['count'] == record_count


@pytest.mark.django_db
@pytest.mark.parametrize('params', [{}, {'currency': 'abc'}, {'currency': 987654}, {'kind': 'trade'}])
def test_currency_activity_needs_an_existing_currency(api_client, params):
    assert api_client.get(URL, params).status_code == 400


@pytest.mark.django_db
def test_currency_activity_rejects_an_unknown_kind(api_client, moon):
    assert api_client.get(URL, {'currency': moon.id, 'kind': 'gift'}).status_code == 400


@pytest.mark.django_db
def test_single_currency_says_how_its_coins_were_sent(api_client, bucky, dmitry, django_assert_num_queries, moon, tnb):
    make_history(bucky, dmitry, moon, tnb)

    # Request savepoints and the currency itself
    with django_assert_num_queries(3):
        response = api_client.get(f'{CURRENCY_URL}/{moon.id}')

    assert response.status_code == 200
    data = response.json()
    # A post that sent 30 coins and a tip of 8: what was sent in private or to oneself does not count
    assert (data['transfer_count'], data['transfer_volume']) == (2, 38)

    response = api_client.get(f'{CURRENCY_URL}/{tnb.id}')
    assert (response.json()['transfer_count'], response.json()['transfer_volume']) == (0, 0)

    # The list has no use for the two
    listed = api_client.get(CURRENCY_URL).json()['results'][0]
    assert 'transfer_count' not in listed and 'transfer_volume' not in listed


@pytest.mark.django_db
def test_updated_currency_still_says_how_its_coins_were_sent(api_client_bucky, bucky, dmitry, tnb_currency):
    currency = baker.make('currencies.Currency', domain=None, owner=bucky, ticker='MINE')
    baker.make('social.Post', owner=bucky, recipient=dmitry, price_amount=4, price_currency=currency)

    response = api_client_bucky.patch(f'{CURRENCY_URL}/{currency.id}', {'description': 'Updated'}, format='multipart')

    assert response.status_code == 200
    assert (response.json()['transfer_count'], response.json()['transfer_volume']) == (1, 4)
