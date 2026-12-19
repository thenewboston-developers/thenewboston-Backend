from django.db.models import BigIntegerField, F, Q, Subquery, Sum
from django.db.models.functions import Coalesce

from ..models.exchange_order import UNFILLED_STATUSES, ExchangeOrder, ExchangeOrderSide

# An open order takes what it offers out of the wallet until it is filled or cancelled: a sell order the coins
# it sells, a buy order the price of the coins it buys. The owner still owns these coins.
SELL_RESERVATION = F('quantity') - F('filled_quantity')
BUY_RESERVATION = (F('quantity') - F('filled_quantity')) * F('price')


def get_open_orders_reserving(currency):
    """The open orders that hold coins of `currency`, `currency` may be an `OuterRef`."""
    return ExchangeOrder.objects.filter(
        Q(side=ExchangeOrderSide.SELL.value, asset_pair__primary_currency=currency)  # type: ignore
        | Q(side=ExchangeOrderSide.BUY.value, asset_pair__secondary_currency=currency),  # type: ignore
        status__in=UNFILLED_STATUSES,
    )


def get_reserved_amount_expression(*, owner, currency):
    """The coins of `currency` that the open orders of `owner` hold, both may be an `OuterRef`."""
    orders = ExchangeOrder.objects.filter(owner=owner, status__in=UNFILLED_STATUSES).order_by()
    sold = (
        orders.filter(side=ExchangeOrderSide.SELL.value, asset_pair__primary_currency=currency)  # type: ignore
        .values('owner')
        .annotate(total=Sum(SELL_RESERVATION))
        .values('total')
    )
    bid = (
        orders.filter(side=ExchangeOrderSide.BUY.value, asset_pair__secondary_currency=currency)  # type: ignore
        .values('owner')
        .annotate(total=Sum(BUY_RESERVATION))
        .values('total')
    )
    return Coalesce(Subquery(sold, output_field=BigIntegerField()), 0) + Coalesce(
        Subquery(bid, output_field=BigIntegerField()), 0
    )


def get_reserved_amounts(user):
    """What the open orders of `user` hold, as `{currency_id: {'amount': ..., 'order_count': ...}}`."""
    reserved = {}
    orders = ExchangeOrder.objects.filter(owner=user, status__in=UNFILLED_STATUSES).values_list(
        'side',
        'quantity',
        'filled_quantity',
        'price',
        'asset_pair__primary_currency_id',
        'asset_pair__secondary_currency_id',
    )
    for side, quantity, filled_quantity, price, primary_currency_id, secondary_currency_id in orders:
        unfilled_quantity = quantity - filled_quantity
        if side == ExchangeOrderSide.SELL.value:  # type: ignore
            currency_id, amount = primary_currency_id, unfilled_quantity
        else:
            currency_id, amount = secondary_currency_id, unfilled_quantity * price

        item = reserved.setdefault(currency_id, {'amount': 0, 'order_count': 0})
        item['amount'] += amount
        item['order_count'] += 1

    return reserved
