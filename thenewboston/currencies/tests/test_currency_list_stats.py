import pytest
from model_bakery import baker

from thenewboston.exchange.models import AssetPair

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


FIGURES = ('asset_pair_id', 'holder_count', 'price', 'total_minted', 'user_balance')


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
        'holder_count': 3,
        'price': 6,
        'total_minted': 400,
        'user_balance': 30,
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
        'holder_count': 2,
        'price': 2,
        'total_minted': 70,
        'user_balance': 11,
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
