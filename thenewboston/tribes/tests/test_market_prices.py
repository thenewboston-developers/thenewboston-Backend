"""The market's prices: what each good last traded for, how that moved in a day, and its history in spans of time."""

from datetime import UTC, datetime, timedelta

import pytest
from django.utils import timezone

from thenewboston.tribes.models import MarketTrade
from thenewboston.tribes.prices import price_board, span_seconds

from .test_integrity import action, client_for, snapshot
from .test_market_trades import stock

pytestmark = pytest.mark.django_db(transaction=True)

HOUR = 3600
# A whole hour, so that the spans of the history begin where the test says they do
NOON = datetime(2026, 12, 10, 12, tzinfo=UTC)


def at(hours=0, minutes=0):
    return NOON + timedelta(hours=hours, minutes=minutes)


def trade(tournament, item, price, quantity, made):
    return MarketTrade.objects.create(
        tournament=tournament,
        item=item,
        price=price,
        quantity=quantity,
        total=price * quantity,
        buyer_account='personal',
        seller_account='market',
        created_at=made,
    )


def week(game, starts_at):
    tournament = game['tournament']
    tournament.starts_at, tournament.ends_at = starts_at, starts_at + timedelta(days=7)
    tournament.save(update_fields=['starts_at', 'ends_at'])
    return tournament


def good(board, item):
    return next(row for row in board['items'] if row['item'] == item)


def test_a_good_is_compared_with_where_it_stood_a_day_earlier(active_game):
    tournament = week(active_game, at(-72))
    trade(tournament, 'timber', 10, 4, at(-50))
    trade(tournament, 'timber', 14, 2, at(-30))
    trade(tournament, 'timber', 9, 1, at(-20))
    trade(tournament, 'timber', 21, 3, at(-2))
    board = price_board(tournament.pk, now=at())
    assert board['as_of'] == at().isoformat()
    assert board['interval'] == HOUR
    timber = good(board, 'timber')
    # The last trade a day or more ago was at 14
    assert (timber['last'], timber['reference'], timber['basis'], timber['change']) == (21, 14, 'day', 7)
    assert timber['last_at'] == at(-2).isoformat()
    assert (timber['high'], timber['low']) == (21, 9)
    assert (timber['quantity'], timber['volume'], timber['trades']) == (10, 40 + 28 + 9 + 63, 4)
    assert timber['day'] == {'high': 21, 'low': 9, 'quantity': 4, 'volume': 72, 'trades': 2}


def test_a_good_that_first_traded_within_the_day_is_compared_with_its_first_trade(active_game):
    tournament = week(active_game, at(-72))
    trade(tournament, 'coal', 8, 5, at(-3))
    trade(tournament, 'coal', 6, 5, at(-1))
    trade(tournament, 'stone', 4, 1, at(-40))
    board = price_board(tournament.pk, now=at())
    # Listed by name, and only goods that have traded
    assert [row['item'] for row in board['items']] == ['coal', 'stone']
    coal, stone = board['items']
    assert (coal['reference'], coal['basis'], coal['change']) == (8, 'first', -2)
    # Nothing traded in the last day: the price has not moved, and the day's figures are empty
    assert (stone['last'], stone['reference'], stone['basis'], stone['change']) == (4, 4, 'day', 0)
    assert stone['day'] == {'high': None, 'low': None, 'quantity': 0, 'volume': 0, 'trades': 0}


def test_the_history_is_one_candle_for_each_span_that_had_a_trade(active_game):
    tournament = week(active_game, at(-72))
    for price, quantity, made in (
        (10, 2, at(-5, 5)),
        (16, 1, at(-5, 20)),
        (7, 4, at(-5, 40)),
        (12, 3, at(-5, 59)),
        # Nothing trades for two hours, so those spans are left out
        (13, 6, at(-2)),
    ):
        trade(tournament, 'iron_ore', price, quantity, made)
    candles = good(price_board(tournament.pk, now=at()), 'iron_ore')['candles']
    first, second = int(at(-5).timestamp()), int(at(-2).timestamp())
    assert candles == [
        # start, open, high, low, close, quantity, volume
        [first, 10, 16, 7, 12, 10, 20 + 16 + 28 + 36],
        [second, 13, 13, 13, 13, 6, 78],
    ]


def test_trades_made_at_the_same_moment_keep_the_order_they_were_made_in(active_game):
    tournament = week(active_game, at(-72))
    trade(tournament, 'fish', 5, 1, at(-1))
    trade(tournament, 'fish', 9, 1, at(-1))
    fish = good(price_board(tournament.pk, now=at()), 'fish')
    assert (fish['last'], fish['candles'][0][1:5]) == (9, [5, 9, 5, 9])


def test_a_finished_tournament_counts_its_last_day_from_its_end(active_game):
    tournament = week(active_game, at(-240))
    end = tournament.ends_at
    trade(tournament, 'wheat', 20, 1, end - timedelta(hours=30))
    trade(tournament, 'wheat', 25, 2, end - timedelta(hours=3))
    board = price_board(tournament.pk, now=at())
    assert board['as_of'] == end.isoformat()
    wheat = good(board, 'wheat')
    assert (wheat['reference'], wheat['basis'], wheat['change']) == (20, 'day', 5)
    assert wheat['day']['trades'] == 1


@pytest.mark.parametrize(
    'length, interval',
    [
        (timedelta(hours=6), 900),
        (timedelta(hours=50), 900),
        (timedelta(days=7), HOUR),
        (timedelta(days=30), 4 * HOUR),
        (timedelta(days=90), 24 * HOUR),
        (timedelta(days=900), 24 * HOUR),
    ],
)
def test_a_span_is_the_shortest_that_keeps_the_tournament_within_two_hundred(active_game, length, interval):
    tournament = active_game['tournament']
    tournament.ends_at = tournament.starts_at + length
    assert span_seconds(tournament) == interval


def test_prices_follow_the_market_and_are_public(active_game):
    game = active_game
    tournament = game['tournament']
    client = client_for()
    response = client.get('/api/tribes/prices', {'tournament_id': tournament.pk})
    assert response.status_code == 200
    assert response.data['items'] == []
    timber = stock(snapshot(game['alice'], tournament), 'timber')
    action(game['bob'], tournament, 'fill_listing', listing_id=timber['id'], account='personal', quantity=3)
    action(game['bob'], tournament, 'fill_listing', listing_id=timber['id'], account='personal', quantity=2)
    # Signed out
    board = client.get('/api/tribes/prices', {'tournament_id': tournament.pk}).data
    assert timezone.now() - datetime.fromisoformat(board['as_of']) < timedelta(minutes=1)
    (row,) = board['items']
    price = timber['price']
    assert (row['item'], row['last'], row['reference'], row['basis'], row['change']) == (
        'timber',
        price,
        price,
        'first',
        0,
    )
    assert (row['quantity'], row['volume'], row['trades']) == (5, 5 * price, 2)
    assert row['day'] == {'high': price, 'low': price, 'quantity': 5, 'volume': 5 * price, 'trades': 2}
    assert sum(candle[5] for candle in row['candles']) == 5


def test_prices_are_refused_for_unknown_retired_or_malformed_tournaments(active_game):
    tournament = active_game['tournament']
    client = client_for()
    assert client.get('/api/tribes/prices', {'tournament_id': tournament.pk + 1}).status_code == 404
    assert client.get('/api/tribes/prices').status_code == 400
    assert client.get('/api/tribes/prices', {'tournament_id': 'timber'}).status_code == 400
    tournament.gameplay_retired_at = timezone.now()
    tournament.save(update_fields=['gameplay_retired_at'])
    assert client.get('/api/tribes/prices', {'tournament_id': tournament.pk}).status_code == 404
