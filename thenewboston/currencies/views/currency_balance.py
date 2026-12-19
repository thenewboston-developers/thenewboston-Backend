from django.db.models import DecimalField, ExpressionWrapper, F, OuterRef, Sum, Value, Window
from django.db.models.functions import Cast, Rank
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import generics
from rest_framework.permissions import IsAuthenticatedOrReadOnly

from thenewboston.exchange.utils.reserved import get_reserved_amount_expression
from thenewboston.general.pagination import CustomPageNumberPagination
from thenewboston.wallets.models import Wallet

from ..filters.currency_balance import CurrencyBalanceFilter
from ..models import Mint
from ..serializers.currency_balance import CurrencyBalanceSerializer


class CurrencyBalanceListView(generics.ListAPIView):
    filter_backends = [DjangoFilterBackend]
    filterset_class = CurrencyBalanceFilter
    pagination_class = CustomPageNumberPagination
    permission_classes = [IsAuthenticatedOrReadOnly]
    serializer_class = CurrencyBalanceSerializer

    def get_queryset(self):
        currency_id = self.request.GET.get('currency')
        # Coins that wait in an open order have left the wallet, but they still belong to the member
        queryset = (
            Wallet.objects.filter(currency_id=currency_id)
            .annotate(reserved=get_reserved_amount_expression(owner=OuterRef('owner'), currency=OuterRef('currency')))
            .annotate(total_balance=F('balance') + F('reserved'))
            .filter(total_balance__gt=0)
            .select_related('owner__connect_five_stats', 'currency')
        )
        total_minted = Mint.objects.filter(currency_id=currency_id).aggregate(total=Sum('amount'))['total'] or 0

        if total_minted > 0:
            queryset = queryset.annotate(
                rank=Window(expression=Rank(), order_by=F('total_balance').desc()),
                percentage=ExpressionWrapper(
                    Cast(F('total_balance'), DecimalField(max_digits=20, decimal_places=4)) * 100.0 / total_minted,
                    output_field=DecimalField(max_digits=10, decimal_places=4),
                ),
            )
        else:
            queryset = queryset.annotate(
                rank=Window(expression=Rank(), order_by=F('total_balance').desc()),
                percentage=Value(0, output_field=DecimalField(max_digits=10, decimal_places=4)),
            )

        return queryset.order_by('-total_balance', 'pk')
