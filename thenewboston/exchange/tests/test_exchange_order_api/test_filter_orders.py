import pytest

from thenewboston.exchange.models import AssetPair, ExchangeOrder
from thenewboston.exchange.models.exchange_order import ExchangeOrderSide, ExchangeOrderStatus

URL = '/api/exchange-orders'


def make_order(owner, asset_pair, side, *, filled_quantity=0, price=1, quantity=1, status=ExchangeOrderStatus.OPEN):
    # Only the stored order matters here, the reservation of its coins is tested with the creation of orders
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


def read_ids(api_client, params=None):
    response = api_client.get(URL, params or {})
    assert response.status_code == 200
    return {order['id'] for order in response.json()['results']}


@pytest.mark.django_db
def test_filter_exchange_orders(authenticated_api_client, bucky, dmitry, tnb_currency, yyy_currency, zzz_currency):
    yyy_pair = AssetPair.objects.create(primary_currency=yyy_currency, secondary_currency=tnb_currency)
    zzz_pair = AssetPair.objects.create(primary_currency=zzz_currency, secondary_currency=tnb_currency)
    open_order = make_order(bucky, yyy_pair, ExchangeOrderSide.SELL)
    partly_filled = make_order(
        bucky,
        yyy_pair,
        ExchangeOrderSide.BUY,
        filled_quantity=1,
        quantity=3,
        status=ExchangeOrderStatus.PARTIALLY_FILLED,
    )
    filled = make_order(bucky, yyy_pair, ExchangeOrderSide.BUY, filled_quantity=1, status=ExchangeOrderStatus.FILLED)
    cancelled = make_order(bucky, zzz_pair, ExchangeOrderSide.SELL, status=ExchangeOrderStatus.CANCELLED)
    other_market = make_order(bucky, zzz_pair, ExchangeOrderSide.SELL)
    make_order(dmitry, yyy_pair, ExchangeOrderSide.SELL)

    everything = {open_order.id, partly_filled.id, filled.id, cancelled.id, other_market.id}
    assert read_ids(authenticated_api_client) == everything
    assert read_ids(authenticated_api_client, {'is_open': 'true'}) == {open_order.id, partly_filled.id, other_market.id}
    assert read_ids(authenticated_api_client, {'is_open': 'false'}) == {filled.id, cancelled.id}
    assert read_ids(authenticated_api_client, {'asset_pair': zzz_pair.id}) == {cancelled.id, other_market.id}
    assert read_ids(authenticated_api_client, {'primary_currency': yyy_currency.id}) == {
        open_order.id,
        partly_filled.id,
        filled.id,
    }
    assert read_ids(authenticated_api_client, {'is_open': 'true', 'primary_currency': zzz_currency.id}) == {
        other_market.id
    }


@pytest.mark.django_db
def test_reserved_amounts(
    api_client,
    authenticated_api_client,
    bucky,
    dmitry,
    django_assert_num_queries,
    tnb_currency,
    yyy_currency,
    zzz_currency,
):
    yyy_pair = AssetPair.objects.create(primary_currency=yyy_currency, secondary_currency=tnb_currency)
    zzz_pair = AssetPair.objects.create(primary_currency=zzz_currency, secondary_currency=tnb_currency)
    # A sell order holds the coins that are not sold yet
    make_order(bucky, yyy_pair, ExchangeOrderSide.SELL, quantity=100)
    make_order(
        bucky,
        yyy_pair,
        ExchangeOrderSide.SELL,
        filled_quantity=10,
        quantity=40,
        status=ExchangeOrderStatus.PARTIALLY_FILLED,
    )
    # A buy order holds the price of the coins that are not bought yet
    make_order(bucky, yyy_pair, ExchangeOrderSide.BUY, price=7, quantity=3)
    make_order(
        bucky,
        zzz_pair,
        ExchangeOrderSide.BUY,
        filled_quantity=2,
        price=20,
        quantity=5,
        status=ExchangeOrderStatus.PARTIALLY_FILLED,
    )
    # Orders that are over and the orders of other members hold nothing of the member
    make_order(bucky, zzz_pair, ExchangeOrderSide.SELL, quantity=9, status=ExchangeOrderStatus.CANCELLED)
    make_order(
        bucky, zzz_pair, ExchangeOrderSide.SELL, filled_quantity=9, quantity=9, status=ExchangeOrderStatus.FILLED
    )
    make_order(dmitry, zzz_pair, ExchangeOrderSide.SELL, quantity=50)

    # Request savepoints and the open orders of the member
    with django_assert_num_queries(3):
        response = authenticated_api_client.get(f'{URL}/reserved')

    assert response.status_code == 200
    assert sorted(response.json(), key=lambda item: item['currency']) == sorted(
        [
            {'amount': 21 + 60, 'currency': tnb_currency.id, 'order_count': 2},
            {'amount': 130, 'currency': yyy_currency.id, 'order_count': 2},
        ],
        key=lambda item: item['currency'],
    )

    assert api_client.get(f'{URL}/reserved').status_code == 401
