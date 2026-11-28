from django.conf import settings
from django.db.models import (
    BigIntegerField,
    Case,
    Count,
    F,
    IntegerField,
    OuterRef,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status, viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.filters import OrderingFilter
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticatedOrReadOnly
from rest_framework.response import Response

from thenewboston.exchange.models import AssetPair, TradeHistoryItem
from thenewboston.general.pagination import CustomPageNumberPagination
from thenewboston.general.permissions import IsObjectOwnerOrReadOnly
from thenewboston.wallets.models import Wallet

from ..filters.currency import CurrencyFilter
from ..models import Currency, Mint
from ..serializers.currency import CurrencyWithStatsSerializer, CurrencyWriteSerializer


class CurrencyOrderingFilter(OrderingFilter):
    """
    Keeps the currencies that have no value to order by (a currency that was never traded has no price) at the end
    in both directions, and gives equal values a fixed order, so no currency repeats or goes missing between pages.
    """

    def filter_queryset(self, request, queryset, view):
        ordering = self.get_ordering(request, queryset, view)
        if not ordering:
            return queryset

        expressions = []
        for field in ordering:
            expression = F(field.lstrip('-'))
            expressions.append(
                expression.desc(nulls_last=True) if field.startswith('-') else expression.asc(nulls_last=True)
            )

        return queryset.order_by(*expressions, 'pk')


def with_stats(queryset, user):
    """
    Adds the figures that are shown next to a currency. Everything is a subquery of the same statement,
    so the number of queries does not depend on the number of currencies.
    """
    default_currency_pairs = AssetPair.objects.filter(
        primary_currency=OuterRef('pk'), secondary_currency__ticker=settings.DEFAULT_CURRENCY_TICKER
    )
    holder_counts = (
        Wallet.objects.filter(currency=OuterRef('pk'), balance__gt=0)
        .order_by()
        .values('currency')
        .annotate(count=Count('pk'))
        .values('count')
    )
    minted_totals = (
        Mint.objects.filter(currency=OuterRef('pk'))
        .order_by()
        .values('currency')
        .annotate(total=Sum('amount'))
        .values('total')
    )
    prices = TradeHistoryItem.objects.filter(
        asset_pair__primary_currency=OuterRef('pk'),
        asset_pair__secondary_currency__ticker=settings.DEFAULT_CURRENCY_TICKER,
    )

    if user.is_authenticated:
        user_balance = Subquery(Wallet.objects.filter(currency=OuterRef('pk'), owner=user).values('balance')[:1])
    else:
        user_balance = Value(None, output_field=BigIntegerField())

    return queryset.annotate(
        asset_pair_id=Subquery(default_currency_pairs.values('pk')[:1]),
        holder_count=Coalesce(Subquery(holder_counts, output_field=IntegerField()), 0),
        # Prices are quoted in the default currency, which makes one of its own coins worth exactly one
        price=Case(
            When(ticker=settings.DEFAULT_CURRENCY_TICKER, then=Value(1)),
            default=Subquery(prices.values('price')[:1]),
            output_field=BigIntegerField(),
        ),
        total_minted=Coalesce(Subquery(minted_totals, output_field=BigIntegerField()), 0),
        user_balance=user_balance,
    )


class CurrencyViewSet(viewsets.ModelViewSet):
    filter_backends = [DjangoFilterBackend, CurrencyOrderingFilter]
    filterset_class = CurrencyFilter
    ordering = ['-created_date']
    ordering_fields = ['created_date', 'holder_count', 'modified_date', 'price', 'ticker', 'total_minted']
    pagination_class = CustomPageNumberPagination
    parser_classes = (MultiPartParser, FormParser)
    permission_classes = [IsAuthenticatedOrReadOnly, IsObjectOwnerOrReadOnly]
    queryset = Currency.objects.select_related('owner__connect_five_stats')

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        currency = serializer.save()

        return Response(self.serialize_with_stats(currency), status=status.HTTP_201_CREATED)

    def get_queryset(self):
        queryset = super().get_queryset()

        if self.action in ['list', 'retrieve']:
            return with_stats(queryset, self.request.user)

        return queryset

    def get_serializer_class(self):
        if self.action in ['create', 'partial_update', 'update']:
            return CurrencyWriteSerializer

        return CurrencyWithStatsSerializer

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.ticker == settings.DEFAULT_CURRENCY_TICKER:
            raise ValidationError({'detail': 'The default currency cannot be deleted.'})
        return super().destroy(request, *args, **kwargs)

    def serialize_with_stats(self, currency):
        # A currency that was just written is read once more, so every response describes a currency the same way
        currency = with_stats(self.queryset.all(), self.request.user).get(pk=currency.pk)
        return CurrencyWithStatsSerializer(currency, context={'request': self.request}).data

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, context={'request': request}, partial=partial)
        serializer.is_valid(raise_exception=True)
        currency = serializer.save()

        return Response(self.serialize_with_stats(currency))
