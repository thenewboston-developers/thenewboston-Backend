from datetime import timedelta

from django.db.models import Max, Min
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticatedOrReadOnly
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import AssetPair, Trade

# A chart has no use for more points than it has pixels to draw them with
MAX_POINTS = 300

RANGE_ALL = 'all'
# The stretches of time a history can be limited to, each of which ends now
RANGE_DURATIONS = {'day': timedelta(days=1), 'week': timedelta(days=7), 'month': timedelta(days=30)}


class TradePriceHistoryParamsSerializer(serializers.Serializer):
    asset_pair = serializers.PrimaryKeyRelatedField(queryset=AssetPair.objects.all())
    # Optional: only the last day, week or month (30 days)
    range = serializers.ChoiceField(choices=(RANGE_ALL, *RANGE_DURATIONS), default=RANGE_ALL)


def get_price_points(trades):
    """
    Returns the price after each trade. A history with more trades than `MAX_POINTS` is cut into that many equal
    stretches of time, each of which is left with the price it ended on.
    """
    if len(trades) <= MAX_POINTS:
        return [{'date': created_date, 'price': price} for created_date, price, _ in trades]

    first_date = trades[0][0]
    duration = (trades[-1][0] - first_date).total_seconds()
    points = {}

    for created_date, price, _ in trades:
        elapsed = (created_date - first_date).total_seconds()
        index = min(int(elapsed / duration * MAX_POINTS), MAX_POINTS - 1) if duration else 0
        # Trades arrive in order, so the last trade of a stretch is the one that stays
        points[index] = {'date': created_date, 'price': price}

    return list(points.values())


class TradePriceHistoryView(APIView):
    """
    The price history of a currency pair in a form that is small enough for a page that only draws it: the price
    over time and a few totals, instead of every trade or every candlestick.

    Without `range` the history is the whole one. With it, the points and the totals (`high`, `low`, `trade_count`,
    `volume`) are those of the last day, week or month, `start_date` is where that stretch begins and `open` the
    price the pair had at that moment (`None` when it had not been traded before). The dates of the first and the
    last trade are always those of the whole history.
    """

    permission_classes = [IsAuthenticatedOrReadOnly]

    @staticmethod
    def get(request):
        serializer = TradePriceHistoryParamsSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        asset_pair = serializer.validated_data['asset_pair']
        history_range = serializer.validated_data['range']

        all_trades = Trade.objects.filter_by_asset_pair(asset_pair.id)
        open_price = None
        start_date = None
        trades = all_trades

        if duration := RANGE_DURATIONS.get(history_range):
            start_date = timezone.now() - duration
            trades = all_trades.filter(created_date__gte=start_date)

        trades = list(trades.order_by('created_date', 'pk').values_list('created_date', 'price', 'filled_quantity'))
        prices = [price for _, price, _ in trades]

        if start_date is None:
            first_trade_date = trades[0][0] if trades else None
            last_trade_date = trades[-1][0] if trades else None
        else:
            dates = all_trades.aggregate(first=Min('created_date'), last=Max('created_date'))
            first_trade_date, last_trade_date = dates['first'], dates['last']
            open_price = (
                all_trades.filter(created_date__lt=start_date)
                .order_by('-created_date', '-pk')
                .values_list('price', flat=True)
                .first()
            )

        return Response(
            {
                'asset_pair': asset_pair.id,
                'first_trade_date': first_trade_date,
                'high': max(prices, default=None),
                'last_trade_date': last_trade_date,
                'low': min(prices, default=None),
                'open': open_price,
                'points': get_price_points(trades),
                'range': history_range,
                'start_date': start_date,
                'trade_count': len(trades),
                'volume': sum(quantity for _, _, quantity in trades),
            }
        )
