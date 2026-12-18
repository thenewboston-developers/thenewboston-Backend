from django.conf import settings
from django.db.models import F
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticatedOrReadOnly

from thenewboston.general.pagination import CustomPageNumberPagination

from ..filters.asset_pair import AssetPairFilter
from ..models import AssetPair
from ..serializers.asset_pair import AssetPairSerializer


class AssetPairViewSet(viewsets.ReadOnlyModelViewSet):
    filterset_class = AssetPairFilter
    pagination_class = CustomPageNumberPagination
    permission_classes = [IsAuthenticatedOrReadOnly]
    queryset = AssetPair.objects.select_related(
        'primary_currency__owner__connect_five_stats',
        'secondary_currency__owner__connect_five_stats',
    )
    serializer_class = AssetPairSerializer

    @action(detail=False, filter_backends=[])
    def markets(self, request):
        """Pair links and last prices for wallets, including pairs that have never traded."""
        markets = (
            self.get_queryset()
            .filter(secondary_currency__ticker=settings.DEFAULT_CURRENCY_TICKER)
            .order_by('pk')
            .values('id', 'primary_currency_id', price=F('trade_history_items__price'))
        )
        return self.get_paginated_response(self.paginate_queryset(markets))
