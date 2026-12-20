from datetime import datetime, timedelta, timezone

import pytest
from freezegun import freeze_time
from model_bakery import baker

from thenewboston.exchange.models import AssetPair
from thenewboston.exchange.views import trade_price_history

from .test_trade_history_query_counts import create_trades

URL = '/api/trade-price-history'
START = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)


def to_json(date):
    return date.isoformat().replace('+00:00', 'Z')


@pytest.fixture
def asset_pair(tnb_currency, yyy_currency):
    return AssetPair.objects.create(primary_currency=yyy_currency, secondary_currency=tnb_currency)


@pytest.mark.django_db
def test_price_history_of_a_pair_that_was_never_traded(api_client, asset_pair):
    response = api_client.get(URL, {'asset_pair': asset_pair.id})

    assert response.status_code == 200
    assert response.json() == {
        'asset_pair': asset_pair.id,
        'first_trade_date': None,
        'high': None,
        'last_trade_date': None,
        'low': None,
        'open': None,
        'points': [],
        'range': 'all',
        'start_date': None,
        'trade_count': 0,
        'volume': 0,
    }


@pytest.mark.django_db
def test_price_history_has_the_price_after_every_trade_and_the_totals(
    api_client, asset_pair, bucky, django_assert_num_queries, tnb_currency
):
    dates = [START, START + timedelta(hours=1), START + timedelta(days=40)]
    # Saved out of order on purpose: the history is ordered by the time of the trades
    create_trades(asset_pair, bucky, [(dates[2], 7, 3), (dates[0], 5, 10), (dates[1], 9, 4)])
    # The trades of another pair are not part of this history
    other_pair = AssetPair.objects.create(
        primary_currency=baker.make('currencies.Currency'), secondary_currency=tnb_currency
    )
    create_trades(other_pair, bucky, [(START, 999, 999)])

    # Request savepoints, the currency pair and its trades
    with django_assert_num_queries(4):
        response = api_client.get(URL, {'asset_pair': asset_pair.id})

    assert response.status_code == 200
    assert response.json() == {
        'asset_pair': asset_pair.id,
        'first_trade_date': to_json(dates[0]),
        'high': 9,
        'last_trade_date': to_json(dates[2]),
        'low': 5,
        'open': None,
        'points': [
            {'date': to_json(dates[0]), 'price': 5},
            {'date': to_json(dates[1]), 'price': 9},
            {'date': to_json(dates[2]), 'price': 7},
        ],
        'range': 'all',
        'start_date': None,
        'trade_count': 3,
        'volume': 17,
    }


@pytest.mark.django_db
def test_long_price_history_is_thinned_out(api_client, asset_pair, bucky, monkeypatch):
    monkeypatch.setattr(trade_price_history, 'MAX_POINTS', 4)
    # Ten trades an hour apart, priced 1 to 10: the nine hours fall into four stretches of 2 hours 15 minutes
    dates = [START + timedelta(hours=index) for index in range(10)]
    create_trades(asset_pair, bucky, [(date, index + 1, 1) for index, date in enumerate(dates)])

    response = api_client.get(URL, {'asset_pair': asset_pair.id})

    assert response.status_code == 200
    data = response.json()
    # Every stretch keeps the price it ended on, and the history still ends on the last trade
    assert data['points'] == [
        {'date': to_json(dates[2]), 'price': 3},
        {'date': to_json(dates[4]), 'price': 5},
        {'date': to_json(dates[6]), 'price': 7},
        {'date': to_json(dates[9]), 'price': 10},
    ]
    # The totals still cover every trade
    assert (data['high'], data['low'], data['trade_count'], data['volume']) == (10, 1, 10, 10)


@pytest.mark.django_db
def test_long_price_history_of_a_single_moment_is_one_point(api_client, asset_pair, bucky, monkeypatch):
    monkeypatch.setattr(trade_price_history, 'MAX_POINTS', 2)
    create_trades(asset_pair, bucky, [(START, price, 1) for price in (4, 6, 8)])

    response = api_client.get(URL, {'asset_pair': asset_pair.id})

    assert response.status_code == 200
    assert response.json()['points'] == [{'date': to_json(START), 'price': 8}]


@pytest.mark.django_db
@freeze_time('2026-06-30 12:00:00')
def test_price_history_of_a_range_starts_from_the_price_before_it(
    api_client, asset_pair, bucky, django_assert_num_queries
):
    now = datetime(2026, 6, 30, 12, tzinfo=timezone.utc)
    dates = [
        now - timedelta(days=45),
        now - timedelta(days=10),
        now - timedelta(days=7),
        now - timedelta(days=2),
        now - timedelta(hours=3),
    ]
    create_trades(asset_pair, bucky, [(date, price, 2) for date, price in zip(dates, (4, 6, 8, 5, 9))])

    # Request savepoints, the currency pair, the trades of the week, the dates of the whole history and the
    # price before the week
    with django_assert_num_queries(6):
        response = api_client.get(URL, {'asset_pair': asset_pair.id, 'range': 'week'})

    assert response.status_code == 200
    # A trade at the very start of the range is part of it
    assert response.json() == {
        'asset_pair': asset_pair.id,
        'first_trade_date': to_json(dates[0]),
        'high': 9,
        'last_trade_date': to_json(dates[4]),
        'low': 5,
        'open': 6,
        'points': [
            {'date': to_json(dates[2]), 'price': 8},
            {'date': to_json(dates[3]), 'price': 5},
            {'date': to_json(dates[4]), 'price': 9},
        ],
        'range': 'week',
        'start_date': to_json(dates[2]),
        'trade_count': 3,
        'volume': 6,
    }

    data = api_client.get(URL, {'asset_pair': asset_pair.id, 'range': 'day'}).json()
    assert (data['open'], data['trade_count'], data['high'], data['low']) == (5, 1, 9, 9)
    assert data['start_date'] == to_json(now - timedelta(days=1))

    data = api_client.get(URL, {'asset_pair': asset_pair.id, 'range': 'month'}).json()
    assert (data['open'], data['trade_count'], data['volume']) == (4, 4, 8)


@pytest.mark.django_db
@freeze_time('2026-06-30 12:00:00')
def test_price_history_of_a_range_without_trades_keeps_the_price_it_started_with(api_client, asset_pair, bucky):
    now = datetime(2026, 6, 30, 12, tzinfo=timezone.utc)
    create_trades(asset_pair, bucky, [(now - timedelta(days=3), 12, 1)])

    data = api_client.get(URL, {'asset_pair': asset_pair.id, 'range': 'day'}).json()

    assert (data['open'], data['points'], data['trade_count']) == (12, [], 0)
    assert (data['high'], data['low'], data['volume']) == (None, None, 0)
    assert data['first_trade_date'] == data['last_trade_date'] == to_json(now - timedelta(days=3))

    # A pair that was first traded inside the range had no price before it
    data = api_client.get(URL, {'asset_pair': asset_pair.id, 'range': 'week'}).json()
    assert (data['open'], data['trade_count']) == (None, 1)


@pytest.mark.django_db
@pytest.mark.parametrize(
    'params', [{}, {'asset_pair': 'abc'}, {'asset_pair': 987654}, {'asset_pair': None, 'range': 'year'}]
)
def test_price_history_needs_an_existing_asset_pair_and_a_known_range(api_client, asset_pair, params):
    if 'range' in params:
        params = {**params, 'asset_pair': asset_pair.id}

    response = api_client.get(URL, params)

    assert response.status_code == 400
