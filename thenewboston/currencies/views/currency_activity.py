from rest_framework.permissions import IsAuthenticatedOrReadOnly
from rest_framework.response import Response
from rest_framework.views import APIView

from thenewboston.exchange.models import Trade
from thenewboston.general.pagination import CustomPageNumberPagination
from thenewboston.general.utils.merged_pages import read_merged_page
from thenewboston.general.utils.text import truncate_text

from ..models import Mint
from ..serializers.currency_activity import (
    KIND_MINT,
    KIND_TRADE,
    KIND_TRANSFER,
    KINDS,
    SIDE_BUY,
    SIDE_SELL,
    CurrencyActivityParamsSerializer,
    CurrencyActivitySerializer,
)
from ..utils.transfers import get_comment_tips, get_post_transfers

# A line of the activity quotes the start of a post or a comment, the rest is one click away
MAX_CONTENT_LENGTH = 140


class Source:
    """One kind of record that says what happened to the coins of a currency, in public."""

    kind: str
    name: str
    date_field = 'created_date'
    related_fields: tuple[str, ...] = ()

    def __init__(self, currency_id):
        self.currency_id = currency_id

    def get_queryset(self):
        raise NotImplementedError

    def get_values(self, record):
        """The amount, the two members and whatever else the kind of record says."""
        raise NotImplementedError

    def build_items(self, ids):
        records = self.get_queryset().filter(pk__in=ids).select_related(*self.related_fields)
        return {
            record.pk: {
                'comment_id': None,
                'content': None,
                'id': f'{self.name}-{record.pk}',
                'kind': self.kind,
                'post_id': None,
                'price': None,
                'price_currency': None,
                'sender': None,
                'side': None,
                'timestamp': getattr(record, self.date_field),
                **self.get_values(record),
            }
            for record in records
        }


class MintSource(Source):
    kind = KIND_MINT
    name = 'mint'
    related_fields = ('owner',)

    def get_queryset(self):
        return Mint.objects.filter(currency_id=self.currency_id)

    def get_values(self, record):
        return {'amount': record.amount, 'recipient': record.owner}


class TradeSource(Source):
    """The trades of the currency itself. What the currency paid for in the trades of other currencies is theirs."""

    kind = KIND_TRADE
    name = 'trade'
    related_fields = ('buy_order__asset_pair__secondary_currency', 'buy_order__owner', 'sell_order__owner')

    def get_queryset(self):
        return Trade.objects.filter(buy_order__asset_pair__primary_currency_id=self.currency_id)

    def get_values(self, record):
        buy_order = record.buy_order
        sell_order = record.sell_order
        # The order that came later is the one that accepted the offer of the other
        is_buy = (buy_order.created_date, buy_order.pk) > (sell_order.created_date, sell_order.pk)
        return {
            'amount': record.filled_quantity,
            'price': record.price,
            'price_currency': buy_order.asset_pair.secondary_currency,
            'recipient': buy_order.owner,
            'sender': sell_order.owner,
            'side': SIDE_BUY if is_buy else SIDE_SELL,
        }


class PostSource(Source):
    kind = KIND_TRANSFER
    name = 'post'
    related_fields = ('owner', 'recipient')

    def get_queryset(self):
        return get_post_transfers(self.currency_id)

    def get_values(self, record):
        return {
            'amount': record.price_amount,
            'content': truncate_text(record.content, MAX_CONTENT_LENGTH),
            'post_id': record.pk,
            'recipient': record.recipient,
            'sender': record.owner,
        }


class CommentSource(Source):
    kind = KIND_TRANSFER
    name = 'comment'
    related_fields = ('owner', 'post__owner')

    def get_queryset(self):
        return get_comment_tips(self.currency_id)

    def get_values(self, record):
        return {
            'amount': record.price_amount,
            'comment_id': record.pk,
            'content': truncate_text(record.content, MAX_CONTENT_LENGTH),
            'post_id': record.post_id,
            # The coins of a comment go to the owner of the post
            'recipient': record.post.owner,
            'sender': record.owner,
        }


SOURCE_CLASSES = (MintSource, TradeSource, PostSource, CommentSource)


class CurrencyActivityListView(APIView):
    """
    What happens with a currency, for everybody to see and newest first: its trades, the coins members send each
    other with a post or as a tip on one, and the mints that made its coins. What members send each other in
    private (direct messages) and what moves between a wallet and another network is not listed.

    `kind_counts` tells how many records of each kind there are, whatever kind was asked for.
    """

    pagination_class = CustomPageNumberPagination
    permission_classes = [IsAuthenticatedOrReadOnly]

    def get(self, request):
        params = CurrencyActivityParamsSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        currency_id = params.validated_data['currency'].pk
        kind = params.validated_data.get('kind')

        sources = {source_class.name: source_class(currency_id) for source_class in SOURCE_CLASSES}
        listed = {name: source for name, source in sources.items() if kind in (None, source.kind)}

        paginator = self.pagination_class()
        page = read_merged_page(
            request, paginator, {name: (source.get_queryset(), source.date_field) for name, source in listed.items()}
        )

        kind_counts = dict.fromkeys(KINDS, 0)
        for name, source in sources.items():
            kind_counts[source.kind] += page.counts[name] if name in listed else source.get_queryset().count()

        items_by_source = {
            name: source.build_items(ids) for name, source in listed.items() if (ids := page.get_ids(name))
        }
        items = [items_by_source[name][pk] for _, name, pk in page.rows if pk in items_by_source[name]]
        return Response(
            {
                'count': page.count,
                **page.get_links(request, paginator),
                'kind_counts': kind_counts,
                'results': CurrencyActivitySerializer(items, context={'request': request}, many=True).data,
            }
        )
