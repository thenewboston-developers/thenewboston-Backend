from rest_framework import serializers
from rest_framework.permissions import IsAuthenticatedOrReadOnly
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import AssetPair, Trade

# A chart has no use for more points than it has pixels to draw them with
MAX_POINTS = 300


class TradePriceHistoryParamsSerializer(serializers.Serializer):
    asset_pair = serializers.PrimaryKeyRelatedField(queryset=AssetPair.objects.all())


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
    The whole price history of a currency pair in a form that is small enough for a page that only draws it:
    the price over time and a few totals, instead of every trade or every candlestick.
    """

    permission_classes = [IsAuthenticatedOrReadOnly]

    @staticmethod
    def get(request):
        serializer = TradePriceHistoryParamsSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        asset_pair = serializer.validated_data['asset_pair']

        trades = list(
            Trade.objects.filter_by_asset_pair(asset_pair.id)
            .order_by('created_date', 'pk')
            .values_list('created_date', 'price', 'filled_quantity')
        )
        prices = [price for _, price, _ in trades]

        return Response(
            {
                'asset_pair': asset_pair.id,
                'first_trade_date': trades[0][0] if trades else None,
                'high': max(prices, default=None),
                'last_trade_date': trades[-1][0] if trades else None,
                'low': min(prices, default=None),
                'points': get_price_points(trades),
                'trade_count': len(trades),
                'volume': sum(quantity for _, _, quantity in trades),
            }
        )
