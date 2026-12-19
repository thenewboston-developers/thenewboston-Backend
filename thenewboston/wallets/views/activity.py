from django.db.models import Count, F, Q, Window
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.utils.urls import remove_query_param, replace_query_param
from rest_framework.views import APIView

from thenewboston.currencies.models import Mint
from thenewboston.direct_messages.models import DirectMessage
from thenewboston.exchange.models import Trade
from thenewboston.general.pagination import CustomPageNumberPagination
from thenewboston.social.models import Comment, Post

from ..models import Wire
from ..models.wire import WireType
from ..serializers.activity import (
    DIRECTION_IN,
    DIRECTION_OUT,
    WalletActivityParamsSerializer,
    WalletActivitySerializer,
)

KIND_DEPOSIT = 'deposit'
KIND_MINT = 'mint'
KIND_TRADE = 'trade'
KIND_TRANSFER = 'transfer'
KIND_WITHDRAWAL = 'withdrawal'

SIDE_BUY = 'buy'
SIDE_SELL = 'sell'


def make_item(*, amount, currency_id, key, kind, timestamp, **extra):
    return {
        'amount': amount,
        'comment_id': None,
        'content': None,
        'counterparty': None,
        'currency': currency_id,
        'id': key,
        'kind': kind,
        'post_id': None,
        'timestamp': timestamp,
        'trade': None,
        **extra,
    }


class Source:
    """One kind of record that changes what a member has of a currency."""

    name: str
    date_field = 'created_date'
    related_fields: tuple[str, ...] = ()

    def __init__(self, user, currency_id):
        self.user = user
        self.currency_id = currency_id

    def get_queryset(self, direction):
        """The records of the member in the currency, `None` when none of them goes in the direction."""
        raise NotImplementedError

    def get_amount(self, record):
        raise NotImplementedError

    def get_extra(self, record):
        return {}

    def get_kind(self, record):
        raise NotImplementedError

    def build_items(self, ids):
        records = self.get_queryset(None).filter(pk__in=ids).select_related(*self.related_fields)
        return {
            record.pk: make_item(
                amount=self.get_amount(record),
                currency_id=self.currency_id,
                key=f'{self.name}-{record.pk}',
                kind=self.get_kind(record),
                timestamp=getattr(record, self.date_field),
                **self.get_extra(record),
            )
            for record in records
        }


class TransferSource(Source):
    is_sent: bool

    def get_amount(self, record):
        return -record.price_amount if self.is_sent else record.price_amount

    def get_kind(self, record):
        return KIND_TRANSFER

    def get_queryset(self, direction):
        if direction == (DIRECTION_IN if self.is_sent else DIRECTION_OUT):
            return None

        return self.get_transfers().filter(price_amount__isnull=False, price_currency_id=self.currency_id)

    def get_transfers(self):
        raise NotImplementedError


class SentPostSource(TransferSource):
    name = 'post-sent'
    is_sent = True
    related_fields = ('recipient__connect_five_stats',)

    def get_extra(self, record):
        return {'content': record.content, 'counterparty': record.recipient, 'post_id': record.pk}

    def get_transfers(self):
        # A post counts as sent when the member owns it
        return Post.objects.filter(owner=self.user)


class ReceivedPostSource(TransferSource):
    name = 'post-received'
    is_sent = False
    related_fields = ('owner__connect_five_stats',)

    def get_extra(self, record):
        return {'content': record.content, 'counterparty': record.owner, 'post_id': record.pk}

    def get_transfers(self):
        return Post.objects.filter(recipient=self.user).exclude(owner=self.user)


class SentCommentSource(TransferSource):
    name = 'comment-sent'
    is_sent = True
    related_fields = ('post__owner__connect_five_stats',)

    def get_extra(self, record):
        return {
            'comment_id': record.pk,
            'content': record.content,
            'counterparty': record.post.owner,
            'post_id': record.post_id,
        }

    def get_transfers(self):
        return Comment.objects.filter(owner=self.user)


class ReceivedCommentSource(TransferSource):
    name = 'comment-received'
    is_sent = False
    related_fields = ('owner__connect_five_stats',)

    def get_extra(self, record):
        return {
            'comment_id': record.pk,
            'content': record.content,
            'counterparty': record.owner,
            'post_id': record.post_id,
        }

    def get_transfers(self):
        # The coins of a comment go to the owner of the post
        return Comment.objects.filter(post__owner=self.user).exclude(owner=self.user)


class DirectMessageSource(Source):
    name = 'direct-message'
    related_fields = ('conversation__user_one__connect_five_stats', 'conversation__user_two__connect_five_stats')

    def get_amount(self, record):
        return -record.price_amount if record.sender_id == self.user.pk else record.price_amount

    def get_extra(self, record):
        return {'counterparty': record.conversation.get_other_user(self.user.pk), 'direct_message_id': record.pk}

    def get_kind(self, record):
        return KIND_TRANSFER

    def get_queryset(self, direction):
        # Both sides see the receipt. The note stays in the conversation.
        messages = DirectMessage.objects.filter(
            Q(conversation__user_one=self.user) | Q(conversation__user_two=self.user),
            price_amount__isnull=False,
            price_currency_id=self.currency_id,
        ).defer('content')
        if direction == DIRECTION_OUT:
            return messages.filter(sender=self.user)
        if direction == DIRECTION_IN:
            return messages.exclude(sender=self.user)
        return messages


class TradeSource(Source):
    """
    A trade moves coins of the primary currency to the buyer and their price, in the secondary currency,
    to the seller. Either of the two may be the requested currency.
    """

    order_field: str
    side: str
    related_fields = ('buy_order__asset_pair__primary_currency', 'buy_order__asset_pair__secondary_currency')

    def is_primary(self, record):
        return record.buy_order.asset_pair.primary_currency_id == self.currency_id

    def get_amount(self, record):
        is_buy = self.side == SIDE_BUY
        if self.is_primary(record):
            return record.filled_quantity if is_buy else -record.filled_quantity

        total = record.filled_quantity * record.price
        return -total if is_buy else total

    def get_extra(self, record):
        asset_pair = record.buy_order.asset_pair
        return {
            'trade': {
                'price': record.price,
                'primary_currency': asset_pair.primary_currency,
                'quantity': record.filled_quantity,
                'secondary_currency': asset_pair.secondary_currency,
                'side': self.side,
            }
        }

    def get_kind(self, record):
        return KIND_TRADE

    def get_queryset(self, direction):
        is_primary = Q(buy_order__asset_pair__primary_currency_id=self.currency_id)
        is_secondary = Q(buy_order__asset_pair__secondary_currency_id=self.currency_id)
        # Buying brings in the primary currency and takes the secondary one, selling is the other way around
        if direction is None:
            currency_filter = is_primary | is_secondary
        elif (direction == DIRECTION_IN) == (self.side == SIDE_BUY):
            currency_filter = is_primary
        else:
            currency_filter = is_secondary

        return Trade.objects.filter(currency_filter, **{f'{self.order_field}__owner': self.user})


class BoughtTradeSource(TradeSource):
    name = 'trade-bought'
    order_field = 'buy_order'
    side = SIDE_BUY


class SoldTradeSource(TradeSource):
    name = 'trade-sold'
    order_field = 'sell_order'
    side = SIDE_SELL


class MintSource(Source):
    name = 'mint'

    def get_amount(self, record):
        return record.amount

    def get_kind(self, record):
        return KIND_MINT

    def get_queryset(self, direction):
        if direction == DIRECTION_OUT:
            return None

        return Mint.objects.filter(currency_id=self.currency_id, owner=self.user)


class WireSource(Source):
    name = 'wire'

    def get_amount(self, record):
        if record.wire_type == WireType.DEPOSIT:
            return record.amount

        # A withdrawal takes the fee of the network out of the wallet too
        return -(record.amount + record.transaction_fee)

    def get_kind(self, record):
        return KIND_DEPOSIT if record.wire_type == WireType.DEPOSIT else KIND_WITHDRAWAL

    def get_queryset(self, direction):
        queryset = Wire.objects.filter(currency_id=self.currency_id, owner=self.user)
        if direction == DIRECTION_IN:
            queryset = queryset.filter(wire_type=WireType.DEPOSIT)
        elif direction == DIRECTION_OUT:
            queryset = queryset.filter(wire_type=WireType.WITHDRAW)

        return queryset


SOURCE_CLASSES = (
    SentPostSource,
    ReceivedPostSource,
    SentCommentSource,
    ReceivedCommentSource,
    DirectMessageSource,
    BoughtTradeSource,
    SoldTradeSource,
    MintSource,
    WireSource,
)


class WalletActivityListView(APIView):
    """
    Everything that changed what the member has of a currency, newest first: coins sent and received through
    posts, comments and direct messages, trades, mints and wires. Orders that wait to be filled are not listed:
    their coins still belong to the member, see the `reserved` action of the exchange orders.
    """

    pagination_class = CustomPageNumberPagination
    permission_classes = [IsAuthenticated]

    def get(self, request):
        params = WalletActivityParamsSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        currency_id = params.validated_data['currency'].pk
        direction = params.validated_data.get('direction')

        paginator = self.pagination_class()
        page_size = paginator.get_page_size(request)
        page_number = self.get_page_number(request, paginator)
        # A page of the merged list never needs more than this many records of a source, so the records read
        # do not grow with the history of the member
        limit = page_number * page_size

        count = 0
        rows = []
        sources = {source_class.name: source_class(request.user, currency_id) for source_class in SOURCE_CLASSES}
        for source in sources.values():
            if (queryset := source.get_queryset(direction)) is None:
                continue

            source_rows = list(
                queryset.annotate(total=Window(expression=Count('pk')))
                .order_by(F(source.date_field).desc(), '-pk')
                .values_list(source.date_field, 'pk', 'total')[:limit]
            )
            if source_rows:
                count += source_rows[0][2]
                rows.extend((timestamp, source.name, pk) for timestamp, pk, _ in source_rows)

        offset = limit - page_size
        if page_number > 1 and offset >= count:
            raise NotFound('Invalid page.')

        rows.sort(reverse=True)
        page_rows = rows[offset:limit]

        items_by_source = {}
        for name, source in sources.items():
            if ids := [pk for _, source_name, pk in page_rows if source_name == name]:
                items_by_source[name] = source.build_items(ids)

        items = [items_by_source[name][pk] for _, name, pk in page_rows if pk in items_by_source[name]]
        url = request.build_absolute_uri()
        page_parameter = paginator.page_query_param
        return Response(
            {
                'count': count,
                'next': replace_query_param(url, page_parameter, page_number + 1) if limit < count else None,
                'previous': self.get_previous_url(url, page_parameter, page_number),
                'results': WalletActivitySerializer(items, context={'request': request}, many=True).data,
            }
        )

    @staticmethod
    def get_page_number(request, paginator):
        try:
            page_number = int(request.query_params.get(paginator.page_query_param, 1))
        except ValueError:
            raise NotFound('Invalid page.')

        if page_number < 1:
            raise NotFound('Invalid page.')

        return page_number

    @staticmethod
    def get_previous_url(url, page_parameter, page_number):
        if page_number <= 1:
            return None

        if page_number == 2:
            return remove_query_param(url, page_parameter)

        return replace_query_param(url, page_parameter, page_number - 1)
