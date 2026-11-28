import django_filters
from django.db.models import Q

from thenewboston.wallets.models import Wallet

from ..models import Currency


class CurrencyFilter(django_filters.FilterSet):
    held = django_filters.BooleanFilter(method='filter_held')
    no_wallet = django_filters.BooleanFilter(method='filter_no_wallet')
    owner = django_filters.NumberFilter(field_name='owner_id')
    search = django_filters.CharFilter(method='filter_search')

    class Meta:
        model = Currency
        fields = ('held', 'no_wallet', 'owner', 'search')

    def filter_held(self, queryset, name, value):
        # The currencies the member has coins of. A visitor has no wallets, so nothing is held
        if not value:
            return queryset

        if not self.request.user.is_authenticated:
            return queryset.none()

        return queryset.filter(
            id__in=Wallet.objects.filter(owner=self.request.user, balance__gt=0).values('currency_id')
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
