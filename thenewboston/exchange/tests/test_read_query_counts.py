from unittest.mock import patch

import pytest
from django.core.files.storage import default_storage
from model_bakery import baker
from rest_framework.test import APIRequestFactory, force_authenticate

from thenewboston.connect_five.models import ConnectFiveStats
from thenewboston.exchange.models import AssetPair, ExchangeOrder, TradeHistoryItem
from thenewboston.exchange.views.asset_pair import AssetPairViewSet
from thenewboston.exchange.views.exchange_order import ExchangeOrderViewSet

from .factories.exchange_order import make_buy_order, make_sell_order


@pytest.mark.django_db
@pytest.mark.parametrize('pair_count', [1, 5])
def test_asset_pair_list_has_constant_queries(django_assert_num_queries, bucky, dmitry, tnb_currency, pair_count):
    ConnectFiveStats.objects.create(user=bucky, elo=1234)
    for index in range(pair_count):
        currency = baker.make('currencies.Currency', owner=dmitry, ticker=f'C{index}')
        AssetPair.objects.create(primary_currency=currency, secondary_currency=tnb_currency)

    request = APIRequestFactory().get('/api/asset-pairs')
    force_authenticate(request, user=bucky)
    with django_assert_num_queries(2):
        response = AssetPairViewSet.as_view({'get': 'list'})(request)

    assert response.status_code == 200
    assert response.data['count'] == pair_count
    for pair in response.data['results']:
        assert pair['primary_currency']['owner']['id'] == dmitry.id
        assert pair['primary_currency']['owner']['connect_five_elo'] is None
        assert pair['secondary_currency']['owner']['id'] == bucky.id
        assert pair['secondary_currency']['owner']['connect_five_elo'] == 1234


@pytest.mark.django_db
def test_asset_pair_markets_use_current_default_currency_prices(
    api_client, authenticated_api_client, tnb_currency, yyy_currency, zzz_currency
):
    traded = AssetPair.objects.create(primary_currency=yyy_currency, secondary_currency=tnb_currency)
    other = AssetPair.objects.create(primary_currency=yyy_currency, secondary_currency=zzz_currency)
    untraded = AssetPair.objects.create(primary_currency=zzz_currency, secondary_currency=tnb_currency)
    history = baker.make(TradeHistoryItem, asset_pair=traded, price=3)
    baker.make(TradeHistoryItem, asset_pair=other, price=9)

    url = '/api/asset-pairs/markets'
    first = api_client.get(url, {'page_size': 1})
    assert first.status_code == 200
    assert first.data['count'] == 2
    assert first.data['next'] is not None
    assert first.data['results'] == [{'id': traded.id, 'primary_currency_id': yyy_currency.id, 'price': 3}]

    TradeHistoryItem.objects.filter(pk=history.pk).update(price=7)
    second = api_client.get(url, {'page_size': 1, 'page': 2})
    assert second.data['next'] is None
    assert second.data['results'] == [{'id': untraded.id, 'primary_currency_id': zzz_currency.id, 'price': None}]
    assert authenticated_api_client.get(url).data['results'] == [
        {'id': traded.id, 'primary_currency_id': yyy_currency.id, 'price': 7},
        *second.data['results'],
    ]


@pytest.mark.django_db
@pytest.mark.parametrize('pair_count', [1, 81])
def test_asset_pair_markets_skip_full_serialization(django_assert_num_queries, bucky, tnb_currency, pair_count):
    for index in range(pair_count):
        currency = baker.make('currencies.Currency', owner=bucky, ticker=f'C{index}')
        AssetPair.objects.create(primary_currency=currency, secondary_currency=tnb_currency)

    request = APIRequestFactory().get('/api/asset-pairs/markets', {'page_size': 100})
    force_authenticate(request, user=bucky)
    with django_assert_num_queries(2), patch.object(default_storage, 'url') as image_url:
        response = AssetPairViewSet.as_view({'get': 'markets'})(request)
        response.render()

    image_url.assert_not_called()
    assert len(response.data['results']) == pair_count
    assert all(set(row) == {'id', 'primary_currency_id', 'price'} for row in response.data['results'])


@pytest.mark.django_db
@pytest.mark.parametrize('order_count', [1, 5])
@pytest.mark.usefixtures('bucky_yyy_wallet', 'dmitry_tnb_wallet')
def test_exchange_order_reads_have_constant_queries(
    django_assert_num_queries, bucky, dmitry, tnb_currency, yyy_currency, order_count
):
    buy_orders = [make_buy_order(bucky, tnb_currency, yyy_currency, price=index + 1) for index in range(order_count)]
    sell_orders = [make_sell_order(dmitry, tnb_currency, yyy_currency, price=index + 1) for index in range(order_count)]
    asset_pair_id = buy_orders[0].asset_pair_id

    request = APIRequestFactory().get('/api/exchange-orders')
    force_authenticate(request, user=bucky)
    with django_assert_num_queries(2):
        response = ExchangeOrderViewSet.as_view({'get': 'list'})(request)

    assert response.status_code == 200
    assert response.data['count'] == order_count
    assert {order['id'] for order in response.data['results']} == {order.id for order in buy_orders}
    for order in response.data['results']:
        assert order['asset_pair']['primary_currency']['id'] == tnb_currency.id
        assert order['asset_pair']['secondary_currency']['id'] == yyy_currency.id

    request = APIRequestFactory().get('/api/exchange-orders/book', {'asset_pair': asset_pair_id})
    force_authenticate(request, user=bucky)
    with django_assert_num_queries(2):
        response = ExchangeOrderViewSet.as_view({'get': 'book'})(request)

    assert response.status_code == 200
    assert [order['id'] for order in response.data['buy_orders']] == [order.id for order in reversed(buy_orders)]
    assert [order['id'] for order in response.data['sell_orders']] == [order.id for order in sell_orders]
    assert ExchangeOrder.objects.count() == order_count * 2
