from rest_framework.permissions import IsAuthenticatedOrReadOnly
from rest_framework.response import Response
from rest_framework.views import APIView

from .currency import with_stats
from ..models import MAX_FEATURED_CURRENCIES, Currency, FeaturedCurrency
from ..serializers.featured_currency import FeaturedCurrencySerializer


class FeaturedCurrencyListView(APIView):
    """
    The currencies the currencies page puts on show, in the order they are shown in. There are only a handful of
    them, so they come as a plain list, each with the same figures the list of currencies has.
    """

    permission_classes = [IsAuthenticatedOrReadOnly]

    @staticmethod
    def get(request):
        featured_currencies = list(FeaturedCurrency.objects.filter(is_active=True)[:MAX_FEATURED_CURRENCIES])
        currencies = with_stats(Currency.objects.select_related('owner__connect_five_stats'), request.user).in_bulk(
            [featured_currency.currency_id for featured_currency in featured_currencies]
        )

        for featured_currency in featured_currencies:
            featured_currency.currency = currencies[featured_currency.currency_id]

        serializer = FeaturedCurrencySerializer(featured_currencies, context={'request': request}, many=True)
        return Response(serializer.data)
