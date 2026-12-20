from django.conf import settings
from django.db.models import (
    BigIntegerField,
    Case,
    Count,
    DateTimeField,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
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

from thenewboston.exchange.models import AssetPair, ExchangeOrder, Trade, TradeHistoryItem
from thenewboston.exchange.models.exchange_order import UNFILLED_STATUSES, ExchangeOrderSide
from thenewboston.exchange.utils.reserved import get_open_orders_reserving, get_reserved_amount_expression
from thenewboston.general.pagination import CustomPageNumberPagination
from thenewboston.general.permissions import IsObjectOwnerOrReadOnly
from thenewboston.wallets.models import Wallet

from ..filters.currency import CurrencyFilter
from ..models import Currency, Mint
from ..serializers.currency import CurrencyDetailSerializer, CurrencyWithStatsSerializer, CurrencyWriteSerializer
from ..utils.transfers import get_comment_tips, get_post_transfers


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
    """Adds the figures the currency list and the currency page show, without a query per currency."""
    default_currency_ticker = settings.DEFAULT_CURRENCY_TICKER
    default_currency_pairs = AssetPair.objects.filter(
        primary_currency=OuterRef('pk'), secondary_currency__ticker=default_currency_ticker
    )
    # Coins that wait in an open order still belong to their owner, so a member who offers all of their coins
    # for sale remains a holder
    holder_counts = (
        Wallet.objects.filter(currency=OuterRef('pk'))
        .filter(
            Q(balance__gt=0) | Exists(get_open_orders_reserving(OuterRef('currency')).filter(owner=OuterRef('owner')))
        )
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
    open_orders = ExchangeOrder.objects.filter(
        asset_pair__primary_currency=OuterRef('pk'),
        asset_pair__secondary_currency__ticker=default_currency_ticker,
        status__in=UNFILLED_STATUSES,
    )
    prices = TradeHistoryItem.objects.filter(
        asset_pair__primary_currency=OuterRef('pk'), asset_pair__secondary_currency__ticker=default_currency_ticker
    )
    trades = Trade.objects.filter(
        buy_order__asset_pair__primary_currency=OuterRef('pk'),
        buy_order__asset_pair__secondary_currency__ticker=default_currency_ticker,
    )

    if user.is_authenticated:
        user_balance = Subquery(Wallet.objects.filter(currency=OuterRef('pk'), owner=user).values('balance')[:1])
        user_reserved = get_reserved_amount_expression(owner=user, currency=OuterRef('pk'))
    else:
        user_balance = Value(None, output_field=BigIntegerField())
        user_reserved = Value(None, output_field=BigIntegerField())

    return queryset.annotate(
        asset_pair_id=Subquery(default_currency_pairs.values('pk')[:1]),
        best_ask=Subquery(
            open_orders.filter(side=ExchangeOrderSide.SELL.value).order_by('price').values('price')[:1],
            output_field=BigIntegerField(),
        ),
        best_bid=Subquery(
            open_orders.filter(side=ExchangeOrderSide.BUY.value).order_by('-price').values('price')[:1],
            output_field=BigIntegerField(),
        ),
        holder_count=Coalesce(Subquery(holder_counts, output_field=IntegerField()), 0),
        last_trade_date=Subquery(
            trades.order_by('-created_date').values('created_date')[:1], output_field=DateTimeField()
        ),
        price=Case(
            When(ticker=default_currency_ticker, then=Value(1)),
            # The last trade says what a coin costs right now. The trade history is brought up to date every few
            # minutes, which would show the price before a trade (or none at all) to the member who just traded
            default=Coalesce(
                Subquery(trades.order_by('-created_date', '-pk').values('price')[:1]),
                Subquery(prices.values('price')[:1]),
            ),
            output_field=BigIntegerField(),
        ),
        total_minted=Coalesce(Subquery(minted_totals, output_field=BigIntegerField()), 0),
        user_balance=user_balance,
        user_reserved=user_reserved,
    )


def with_transfer_stats(queryset):
    """
    Adds how often coins of each currency were sent from one member to another in public, with a post or as a tip
    on one, and how many coins that was. The page of a currency shows the two, the list does not.
    """

    def total(transfers, expression):
        totals = transfers.order_by().values('price_currency').annotate(total=expression).values('total')
        return Coalesce(Subquery(totals, output_field=BigIntegerField()), 0)

    comment_tips = get_comment_tips(OuterRef('pk'))
    post_transfers = get_post_transfers(OuterRef('pk'))

    return queryset.annotate(
        transfer_count=total(comment_tips, Count('pk')) + total(post_transfers, Count('pk')),
        transfer_volume=total(comment_tips, Sum('price_amount')) + total(post_transfers, Sum('price_amount')),
    )


class CurrencyViewSet(viewsets.ModelViewSet):
    filter_backends = [DjangoFilterBackend, CurrencyOrderingFilter]
    filterset_class = CurrencyFilter
    ordering = ['-created_date']
    ordering_fields = [
        'created_date',
        'holder_count',
        'last_trade_date',
        'modified_date',
        'price',
        'ticker',
        'total_minted',
    ]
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

        if self.action == 'list':
            return with_stats(queryset, self.request.user)

        if self.action == 'retrieve':
            return with_transfer_stats(with_stats(queryset, self.request.user))

        return queryset

    def get_serializer_class(self):
        if self.action in ['create', 'partial_update', 'update']:
            return CurrencyWriteSerializer

        if self.action == 'retrieve':
            return CurrencyDetailSerializer

        return CurrencyWithStatsSerializer

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.ticker == settings.DEFAULT_CURRENCY_TICKER:
            raise ValidationError({'detail': 'The default currency cannot be deleted.'})
        return super().destroy(request, *args, **kwargs)

    def serialize_with_stats(self, currency):
        # A currency that was just written is read once more, so every response describes a currency the same way
        currency = with_transfer_stats(with_stats(self.queryset.all(), self.request.user)).get(pk=currency.pk)
        return CurrencyDetailSerializer(currency, context={'request': self.request}).data

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, context={'request': request}, partial=partial)
        serializer.is_valid(raise_exception=True)
        currency = serializer.save()

        return Response(self.serialize_with_stats(currency))
