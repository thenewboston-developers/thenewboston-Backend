import django_filters
from django.conf import settings
from django.db.models import Exists, OuterRef, Q

from thenewboston.exchange.models import ExchangeOrder
from thenewboston.exchange.models.exchange_order import UNFILLED_STATUSES, ExchangeOrderSide
from thenewboston.exchange.utils.reserved import get_open_orders_reserving
from thenewboston.wallets.models import Wallet

from ..models import Currency


class CurrencyFilter(django_filters.FilterSet):
    for_sale = django_filters.BooleanFilter(method='filter_for_sale')
    held = django_filters.BooleanFilter(method='filter_held')
    no_wallet = django_filters.BooleanFilter(method='filter_no_wallet')
    owner = django_filters.NumberFilter(field_name='owner_id')
    search = django_filters.CharFilter(method='filter_search')

    class Meta:
        model = Currency
        fields = ('for_sale', 'held', 'no_wallet', 'owner', 'search')

    def filter_for_sale(self, queryset, name, value):
        # The currencies somebody sells right now, so they can be bought without waiting for a seller
        if not value:
            return queryset

        return queryset.filter(
            Exists(
                ExchangeOrder.objects.filter(
                    asset_pair__primary_currency=OuterRef('pk'),
                    asset_pair__secondary_currency__ticker=settings.DEFAULT_CURRENCY_TICKER,
                    side=ExchangeOrderSide.SELL.value,
                    status__in=UNFILLED_STATUSES,
                )
            )
        )

    def filter_held(self, queryset, name, value):
        # The currencies the member has coins of, in the wallet or waiting in an open order. A visitor has no
        # wallets, so nothing is held
        if not value:
            return queryset

        user = self.request.user
        if not user.is_authenticated:
            return queryset.none()

        return queryset.filter(
            Q(id__in=Wallet.objects.filter(owner=user, balance__gt=0).values('currency_id'))
            | Exists(get_open_orders_reserving(OuterRef('pk')).filter(owner=user))
        )

    def filter_no_wallet(self, queryset, name, value):
        if value and self.request.user.is_authenticated:
            user_wallet_currencies = Wallet.objects.filter(owner=self.request.user).values_list(
                'currency_id', flat=True
            )
            return queryset.exclude(id__in=user_wallet_currencies)
        return queryset

    def filter_search(self, queryset, name, value):
        if not value:
            return queryset

        search_term = value.strip()
        if not search_term:
            return queryset

        return queryset.filter(
            Q(description__icontains=search_term)
            | Q(domain__icontains=search_term)
            | Q(owner__username__icontains=search_term)
            | Q(ticker__icontains=search_term)
        )
