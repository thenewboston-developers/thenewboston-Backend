import django_filters

from ..models import ExchangeOrder
from ..models.exchange_order import UNFILLED_STATUSES


class ExchangeOrderFilter(django_filters.FilterSet):
    asset_pair = django_filters.NumberFilter(field_name='asset_pair_id')
    # `true`: the orders that still wait to be filled, `false`: the orders that were filled or cancelled
    is_open = django_filters.BooleanFilter(method='filter_is_open')
    primary_currency = django_filters.NumberFilter(field_name='asset_pair__primary_currency_id')

    class Meta:
        model = ExchangeOrder
        fields = ('asset_pair', 'is_open', 'primary_currency')

    def filter_is_open(self, queryset, name, value):
        if value is None:
            return queryset

        if value:
            return queryset.filter(status__in=UNFILLED_STATUSES)

        return queryset.exclude(status__in=UNFILLED_STATUSES)
