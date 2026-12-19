from datetime import timedelta

import pytest
from django.utils import timezone
from model_bakery import baker

from thenewboston.currencies.models import Currency
from thenewboston.exchange.models import AssetPair, ExchangeOrder, Trade
from thenewboston.exchange.models.exchange_order import ExchangeOrderSide, ExchangeOrderStatus
from thenewboston.general.utils.datetime import to_iso_format

URL = '/api/currencies'


def make_currency(ticker, *, holders=(), minted=(), price=None, tnb_currency=None, **kwargs):
    currency = baker.make('currencies.Currency', domain=None, logo=None, ticker=ticker, **kwargs)

    for balance in holders:
        baker.make('wallets.Wallet', balance=balance, currency=currency)

    for amount in minted:
        baker.make('currencies.Mint', amount=amount, currency=currency, owner=currency.owner)

    if tnb_currency:
        asset_pair = AssetPair.objects.create(primary_currency=currency, secondary_currency=tnb_currency)
        if price is not None:
            baker.make('exchange.TradeHistoryItem', asset_pair=asset_pair, price=price)

    return currency


def make_order(
    owner, primary_currency, secondary_currency, side, *, filled_quantity=0, price=1, quantity=1, status=None
):
    # Only the stored order matters here, the reservation of its coins is tested with the orders
    asset_pair, _ = AssetPair.objects.get_or_create(
        primary_currency=primary_currency, secondary_currency=secondary_currency
    )
    if status is None:
        status = ExchangeOrderStatus.PARTIALLY_FILLED if filled_quantity else ExchangeOrderStatus.OPEN

    return ExchangeOrder.objects.bulk_create(
        [
            ExchangeOrder(
                asset_pair=asset_pair,
                filled_quantity=filled_quantity,
                owner=owner,
                price=price,
                quantity=quantity,
                side=side.value,
                status=status.value,
            )
        ]
    )[0]


def read_tickers(api_client, query=''):
    response = api_client.get(f'{URL}{query}')
    assert response.status_code == 200
    return [currency['ticker'] for currency in response.json()['results']]


@pytest.mark.django_db
def test_currency_list_shows_the_figures_of_each_currency(api_client, authenticated_api_client, bucky, tnb_currency):
    # A wallet that was emptied no longer counts as a holder
    moon = make_currency('MOON', holders=(40, 5, 0), minted=(100, 250), price=7, tnb_currency=tnb_currency)
    make_currency('WAVE', tnb_currency=tnb_currency)
    baker.make('wallets.Wallet', balance=12, currency=moon, owner=bucky)
    # A price of another market must not be mistaken for the price in the default currency
    other_pair = AssetPair.objects.create(primary_currency=moon, secondary_currency=baker.make('currencies.Currency'))
    baker.make('exchange.TradeHistoryItem', asset_pair=other_pair, price=999)

    response = authenticated_api_client.get(URL)
    assert response.status_code == 200
    currencies = {currency['ticker']: currency for currency in response.json()['results']}

    moon_pair = AssetPair.objects.get(primary_currency=moon, secondary_currency=tnb_currency)
    assert {key: currencies['MOON'][key] for key in ('asset_pair_id', 'holder_count', 'price', 'total_minted')} == {
        'asset_pair_id': moon_pair.id,
        'holder_count': 3,
        'price': 7,
        'total_minted': 350,
    }
    assert currencies['MOON']['user_balance'] == 12

    # Never traded, never minted and nobody holds it
    assert currencies['WAVE']['asset_pair_id'] is not None
    assert currencies['WAVE']['holder_count'] == 0
    assert currencies['WAVE']['price'] is None
    assert currencies['WAVE']['total_minted'] == 0
    assert currencies['WAVE']['user_balance'] is None

    # Prices are quoted in the default currency, so it has no trading desk of its own and one coin is worth one
    assert currencies['TNB']['asset_pair_id'] is None
    assert currencies['TNB']['price'] == 1

    # A visitor gets the same figures, without a balance
    response = api_client.get(URL)
    assert response.status_code == 200
    currencies = {currency['ticker']: currency for currency in response.json()['results']}
    assert currencies['MOON']['holder_count'] == 3
    assert currencies['MOON']['user_balance'] is None


@pytest.mark.django_db
def test_currency_list_orders_by_figures(api_client):
    make_currency('AAA', holders=(1,), minted=(300,))
    make_currency('BBB', holders=(1, 1, 1), minted=(100,))
    make_currency('CCC', holders=(1, 1), minted=(200,))

    assert read_tickers(api_client, '?ordering=-holder_count') == ['BBB', 'CCC', 'AAA']
    assert read_tickers(api_client, '?ordering=holder_count') == ['AAA', 'CCC', 'BBB']
    assert read_tickers(api_client, '?ordering=-total_minted') == ['AAA', 'CCC', 'BBB']


@pytest.mark.django_db
def test_currencies_without_a_price_come_last_in_both_directions(api_client, tnb_currency):
    make_currency('AAA', tnb_currency=tnb_currency)
    make_currency('BBB', price=50, tnb_currency=tnb_currency)
    make_currency('CCC', price=3, tnb_currency=tnb_currency)
    make_currency('DDD', tnb_currency=tnb_currency)

    # The currencies without a price keep the order they were created in
    assert read_tickers(api_client, '?ordering=-price') == ['BBB', 'CCC', 'TNB', 'AAA', 'DDD']
    assert read_tickers(api_client, '?ordering=price') == ['TNB', 'CCC', 'BBB', 'AAA', 'DDD']


@pytest.mark.django_db
def test_currencies_with_equal_figures_are_not_repeated_between_pages(api_client):
    for index in range(6):
        make_currency(f'C{"ABCDEF"[index]}', holders=(1,))

    tickers = []
    for page in (1, 2, 3):
        tickers += read_tickers(api_client, f'?ordering=-holder_count&page={page}&page_size=2')

    assert tickers == ['CA', 'CB', 'CC', 'CD', 'CE', 'CF']


@pytest.mark.django_db
def test_currency_list_held_filter(api_client, authenticated_api_client, bucky, dmitry):
    held = make_currency('HELD')
    emptied = make_currency('EMPTY')
    make_currency('OTHER', holders=(10,))
    baker.make('wallets.Wallet', balance=3, currency=held, owner=bucky)
    baker.make('wallets.Wallet', balance=0, currency=emptied, owner=bucky)
    baker.make('wallets.Wallet', balance=9, currency=emptied, owner=dmitry)

    assert read_tickers(authenticated_api_client, '?held=true') == ['HELD']
    assert sorted(read_tickers(authenticated_api_client, '?held=false')) == ['EMPTY', 'HELD', 'OTHER']
    # A visitor holds nothing
    assert read_tickers(api_client, '?held=true') == []


@pytest.mark.django_db
def test_currency_list_owner_filter(api_client, bucky, dmitry):
    make_currency('MINE', owner=bucky)
    make_currency('ALSO', owner=bucky)
    make_currency('THEIR', owner=dmitry)

    assert sorted(read_tickers(api_client, f'?owner={bucky.id}')) == ['ALSO', 'MINE']
    assert read_tickers(api_client, f'?owner={dmitry.id}') == ['THEIR']


FIGURES = (
    'asset_pair_id',
    'best_ask',
    'best_bid',
    'holder_count',
    'last_trade_date',
    'price',
    'total_minted',
    'user_balance',
    'user_reserved',
)


@pytest.mark.django_db
def test_single_currency_has_the_same_figures_as_the_list(
    api_client, authenticated_api_client, bucky, django_assert_num_queries, tnb_currency
):
    currency = make_currency('SOLO', holders=(5, 9, 0), minted=(400,), price=6, tnb_currency=tnb_currency)
    baker.make('wallets.Wallet', balance=30, currency=currency, owner=bucky)
    asset_pair = AssetPair.objects.get(primary_currency=currency)

    # Request savepoints and the currency itself
    with django_assert_num_queries(3):
        response = authenticated_api_client.get(f'{URL}/{currency.id}')

    assert response.status_code == 200
    data = response.json()
    assert {key: data[key] for key in FIGURES} == {
        'asset_pair_id': asset_pair.id,
        'best_ask': None,
        'best_bid': None,
        'holder_count': 3,
        'last_trade_date': None,
        'price': 6,
        'total_minted': 400,
        'user_balance': 30,
        'user_reserved': 0,
    }
    assert data['ticker'] == 'SOLO'
    assert data['owner']['id'] == currency.owner_id

    response = api_client.get(f'{URL}/{currency.id}')
    assert response.status_code == 200
    assert response.json()['holder_count'] == 3
    assert response.json()['user_balance'] is None


@pytest.mark.django_db
def test_updated_currency_is_returned_with_its_figures(api_client_bucky, bucky, tnb_currency):
    currency = make_currency('MINE', holders=(5,), minted=(70,), owner=bucky, price=2, tnb_currency=tnb_currency)
    baker.make('wallets.Wallet', balance=11, currency=currency, owner=bucky)

    response = api_client_bucky.patch(f'{URL}/{currency.id}', {'description': 'Updated'}, format='multipart')

    assert response.status_code == 200
    data = response.json()
    assert data['description'] == 'Updated'
    assert {key: data[key] for key in FIGURES} == {
        'asset_pair_id': AssetPair.objects.get(primary_currency=currency).id,
        'best_ask': None,
        'best_bid': None,
        'holder_count': 2,
        'last_trade_date': None,
        'price': 2,
        'total_minted': 70,
        'user_balance': 11,
        'user_reserved': 0,
    }


@pytest.mark.django_db
@pytest.mark.parametrize('currency_count', [1, 5])
def test_currency_list_figures_have_constant_query_count(
    authenticated_api_client, django_assert_num_queries, tnb_currency, currency_count
):
    for index in range(currency_count):
        make_currency(f'Q{"ABCDE"[index]}', holders=(1, 2), minted=(10,), price=index + 1, tnb_currency=tnb_currency)

    # Request savepoints and the pagination count/results
    with django_assert_num_queries(4):
        response = authenticated_api_client.get(f'{URL}?ordering=-holder_count&held=false')

    assert response.status_code == 200
    assert response.json()['count'] == currency_count + 1


@pytest.mark.django_db
def test_coins_in_open_orders_still_count_as_held(api_client, authenticated_api_client, bucky, dmitry, tnb_currency):
    moon = make_currency('MOON', minted=(1_000,), tnb_currency=tnb_currency)
    wave = make_currency('WAVE', tnb_currency=tnb_currency)
    make_currency('TREE', tnb_currency=tnb_currency)
    # Everything bucky has of MOON waits to be sold, so the wallet is empty
    baker.make('wallets.Wallet', balance=0, currency=moon, owner=bucky)
    make_order(bucky, moon, tnb_currency, ExchangeOrderSide.SELL, quantity=100)
    make_order(bucky, moon, tnb_currency, ExchangeOrderSide.SELL, filled_quantity=10, quantity=40)
    # Orders that are over hold nothing
    make_order(bucky, moon, tnb_currency, ExchangeOrderSide.SELL, quantity=7, status=ExchangeOrderStatus.CANCELLED)
    make_order(bucky, wave, tnb_currency, ExchangeOrderSide.SELL, quantity=5, status=ExchangeOrderStatus.FILLED)
    # An offer to buy holds its price in the default currency, not the coins it asks for
    make_order(bucky, wave, tnb_currency, ExchangeOrderSide.BUY, filled_quantity=1, price=20, quantity=4)
    # The orders of other members are theirs
    baker.make('wallets.Wallet', balance=3, currency=moon, owner=dmitry)
    make_order(dmitry, moon, tnb_currency, ExchangeOrderSide.SELL, quantity=9)

    response = authenticated_api_client.get(URL)
    assert response.status_code == 200
    currencies = {currency['ticker']: currency for currency in response.json()['results']}
    assert (currencies['MOON']['user_balance'], currencies['MOON']['user_reserved']) == (0, 130)
    assert currencies['MOON']['holder_count'] == 2
    assert (currencies['WAVE']['user_balance'], currencies['WAVE']['user_reserved']) == (None, 0)
    assert currencies['TNB']['user_reserved'] == 60
    assert currencies['TREE']['user_reserved'] == 0

    assert sorted(read_tickers(authenticated_api_client, '?held=true')) == ['MOON', 'TNB']

    # A visitor has no orders
    response = api_client.get(URL)
    assert {currency['user_reserved'] for currency in response.json()['results']} == {None}
    assert read_tickers(api_client, '?held=true') == []

    response = api_client.get('/api/currency-balances', {'currency': moon.id})
    assert response.status_code == 200
    assert [
        (row['owner']['id'], row['balance'], row['reserved'], row['rank'], row['percentage'])
        for row in response.json()['results']
    ] == [(bucky.id, 130, 130, 1, 13), (dmitry.id, 12, 9, 2, 1.2)]


@pytest.mark.django_db
def test_currency_list_shows_what_is_offered_and_when_it_was_last_traded(api_client, bucky, dmitry, tnb_currency):
    moon = make_currency('MOON', tnb_currency=tnb_currency)
    wave = make_currency('WAVE', tnb_currency=tnb_currency)
    tree = make_currency('TREE', tnb_currency=tnb_currency)
    other_currency = make_currency('OTHER')

    make_order(bucky, moon, tnb_currency, ExchangeOrderSide.SELL, price=80)
    make_order(dmitry, moon, tnb_currency, ExchangeOrderSide.SELL, filled_quantity=1, price=75, quantity=3)
    make_order(dmitry, moon, tnb_currency, ExchangeOrderSide.SELL, price=10, status=ExchangeOrderStatus.CANCELLED)
    make_order(bucky, moon, tnb_currency, ExchangeOrderSide.BUY, price=60)
    make_order(dmitry, moon, tnb_currency, ExchangeOrderSide.BUY, price=70)
    make_order(dmitry, moon, tnb_currency, ExchangeOrderSide.BUY, price=99, status=ExchangeOrderStatus.FILLED)
    # Offers of another market are not offers in the default currency
    make_order(bucky, moon, other_currency, ExchangeOrderSide.SELL, price=1)
    make_order(bucky, wave, tnb_currency, ExchangeOrderSide.BUY, price=5)

    now = timezone.now()
    trade_dates = {}
    for currency, age in ((moon, timedelta(days=3)), (wave, timedelta(hours=1))):
        asset_pair = AssetPair.objects.get(primary_currency=currency, secondary_currency=tnb_currency)
        orders = ExchangeOrder.objects.filter(asset_pair=asset_pair)
        for trade_age in (age, age + timedelta(days=30)):
            trade = baker.make(
                'exchange.Trade',
                buy_order=orders.filter(side=ExchangeOrderSide.BUY.value).first(),
                created_date=now - trade_age,
                filled_quantity=1,
                overpayment_amount=0,
                price=5,
                sell_order=orders.first(),
            )
            trade_dates.setdefault(currency.ticker, trade.created_date)

    assert Trade.objects.count() == 4

    response = api_client.get(URL)
    assert response.status_code == 200
    currencies = {currency['ticker']: currency for currency in response.json()['results']}
    assert (currencies['MOON']['best_ask'], currencies['MOON']['best_bid']) == (75, 70)
    assert (currencies['WAVE']['best_ask'], currencies['WAVE']['best_bid']) == (None, 5)
    assert (currencies['TREE']['best_ask'], currencies['TREE']['best_bid']) == (None, None)
    assert currencies['MOON']['last_trade_date'] == to_iso_format(trade_dates['MOON'])
    assert currencies['WAVE']['last_trade_date'] == to_iso_format(trade_dates['WAVE'])
    assert currencies['TREE']['last_trade_date'] is None

    assert read_tickers(api_client, '?for_sale=true') == ['MOON']
    assert len(read_tickers(api_client, '?for_sale=false')) == 5
    # The currencies that were never traded come last, in the order they were created in
    assert read_tickers(api_client, '?ordering=-last_trade_date') == ['WAVE', 'MOON', 'TNB', tree.ticker, 'OTHER']


@pytest.mark.django_db
def test_price_is_the_price_of_the_last_trade(api_client, bucky, dmitry, tnb_currency):
    # The trade history is only brought up to date every few minutes: MOON still has the price before its last
    # trade there, and WAVE, which was just traded for the first time, has none yet
    moon = make_currency('MOON', price=7, tnb_currency=tnb_currency)
    wave = make_currency('WAVE', tnb_currency=tnb_currency)
    make_currency('TREE', price=4, tnb_currency=tnb_currency)

    now = timezone.now()
    for currency, trades in ((moon, ((9, 2), (12, 1))), (wave, ((30, 1),))):
        sell_order = make_order(bucky, currency, tnb_currency, ExchangeOrderSide.SELL)
        buy_order = make_order(dmitry, currency, tnb_currency, ExchangeOrderSide.BUY)
        for price, hours_ago in trades:
            baker.make(
                'exchange.Trade',
                buy_order=buy_order,
                created_date=now - timedelta(hours=hours_ago),
                filled_quantity=1,
                overpayment_amount=0,
                price=price,
                sell_order=sell_order,
            )

    response = api_client.get(URL)
    assert response.status_code == 200
    prices = {currency['ticker']: currency['price'] for currency in response.json()['results']}
    assert prices == {'MOON': 12, 'TNB': 1, 'TREE': 4, 'WAVE': 30}

    assert api_client.get(f'{URL}/{wave.pk}').json()['price'] == 30
    assert read_tickers(api_client, '?ordering=-price') == ['WAVE', 'MOON', 'TREE', 'TNB']

    markets = api_client.get('/api/asset-pairs/markets').json()['results']
    assert {market['primary_currency_id']: market['price'] for market in markets} == {
        moon.pk: 12,
        wave.pk: 30,
        Currency.objects.get(ticker='TREE').pk: 4,
    }
