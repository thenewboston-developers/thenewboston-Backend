"""The market's prices, counted from its public trade log.

Every good that has traded gets the price it last changed hands at, how far that is from where it stood a day
earlier, and its history cut into equal spans of time: the first, highest, lowest and last price of each span, with
how much was traded in it. Nothing here is private. It is the log of trades, counted.
"""

from datetime import timedelta

from django.utils import timezone
from rest_framework.exceptions import NotFound

from .models import Tournament

DAY = timedelta(hours=24)
# The length of one span of the history, in seconds: the shortest that keeps a whole tournament within MAX_SPANS
SPANS = (900, 3600, 4 * 3600, 24 * 3600)
MAX_SPANS = 200


def span_seconds(tournament):
    length = (tournament.ends_at - tournament.starts_at).total_seconds()
    return next((span for span in SPANS if length <= span * MAX_SPANS), SPANS[-1])


def _totals():
    return {'high': None, 'low': None, 'quantity': 0, 'volume': 0, 'trades': 0}


def _count(totals, price, quantity, total):
    totals['high'] = price if totals['high'] is None else max(totals['high'], price)
    totals['low'] = price if totals['low'] is None else min(totals['low'], price)
    totals['quantity'] += quantity
    totals['volume'] += total
    totals['trades'] += 1


def price_board(tournament_id, now=None):
    """Where every traded good stands on a tournament's market, and how it got there.

    `as_of` is the moment the figures are counted to: now, or the tournament's end once it is over. A good's `change`
    is its last price less its `reference`: the price of its last trade a day or more before `as_of` (`basis` is
    `day`), or of its first trade when it has not traded for that long (`basis` is `first`). `day` counts the trades
    of the last 24 hours and the outer figures those of the whole tournament. Each of `candles` is
    `[start, open, high, low, close, quantity, volume]` for one span of `interval` seconds that had a trade, oldest
    first, with `start` in seconds since 1970.
    """
    tournament = (
        Tournament.objects.filter(pk=tournament_id, gameplay_retired_at__isnull=True)
        .only('starts_at', 'ends_at')
        .first()
    )
    if tournament is None:
        raise NotFound('Tournament not found.')
    as_of = min(now or timezone.now(), tournament.ends_at)
    day_start = as_of - DAY
    interval = span_seconds(tournament)
    goods = {}
    trades = tournament.trades.order_by('created_at', 'id').values_list(
        'item', 'price', 'quantity', 'total', 'created_at'
    )
    for item, price, quantity, total, created_at in trades.iterator():
        good = goods.get(item)
        if good is None:
            good = goods[item] = {'item': item, 'first': price, 'before': None, 'day': _totals(), 'candles': []}
            good.update(_totals())
        _count(good, price, quantity, total)
        good['last'], good['last_at'] = price, created_at
        if created_at <= day_start:
            good['before'] = price
        else:
            _count(good['day'], price, quantity, total)
        start = int(created_at.timestamp()) // interval * interval
        candles = good['candles']
        if candles and candles[-1][0] == start:
            candle = candles[-1]
            candle[2], candle[3], candle[4] = max(candle[2], price), min(candle[3], price), price
            candle[5] += quantity
            candle[6] += total
        else:
            candles.append([start, price, price, price, price, quantity, total])
    items = []
    for good in sorted(goods.values(), key=lambda row: row['item']):
        before = good.pop('before')
        first = good.pop('first')
        reference = first if before is None else before
        items.append(
            {
                **good,
                'last_at': good['last_at'].isoformat(),
                'reference': reference,
                'basis': 'first' if before is None else 'day',
                'change': good['last'] - reference,
            }
        )
    return {'as_of': as_of.isoformat(), 'interval': interval, 'items': items}
