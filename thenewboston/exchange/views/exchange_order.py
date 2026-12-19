from django.db import transaction
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.mixins import CreateModelMixin, ListModelMixin, RetrieveModelMixin
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from thenewboston.general.pagination import CustomPageNumberPagination
from thenewboston.general.permissions import IsObjectOwnerOrReadOnly
from thenewboston.general.views.base import UPDATE_METHODS, CustomGenericViewSet, PatchOnlyUpdateModelMixin

from ..filters.exchange_order import ExchangeOrderFilter
from ..models import AssetPair, ExchangeOrder
from ..models.exchange_order import ORDER_PROCESSING_LOCK_ID, UNFILLED_STATUSES, ExchangeOrderSide
from ..serializers.exchange_order import (
    ExchangeOrderCreateSerializer,
    ExchangeOrderReadSerializer,
    ExchangeOrderUpdateSerializer,
)
from ..utils.reserved import get_reserved_amounts


# We do not to support order deletion, because we already have a cancellation mechanism
class ExchangeOrderViewSet(
    # PUT support is dropped due to complications related to updating order amount (related to wallet balances)
    # and also to avoid mess up with primary keys
    CreateModelMixin,
    PatchOnlyUpdateModelMixin,
    RetrieveModelMixin,
    ListModelMixin,
    CustomGenericViewSet,
):
    # We are using declarative style to define serializer classes, queryset, etc., to follow DRF conventions
    serializer_class = ExchangeOrderReadSerializer
    serializer_classes = {'create': ExchangeOrderCreateSerializer, 'partial_update': ExchangeOrderUpdateSerializer}
    assert 'update' not in serializer_classes, 'Avoid PUT support, use PATCH only'
    filterset_class = ExchangeOrderFilter
    pagination_class = CustomPageNumberPagination
    permission_classes = [IsAuthenticated, IsObjectOwnerOrReadOnly]
    limit_to_user_id_field = 'owner_id'
    queryset = ExchangeOrder.objects.order_by('-created_date')

    # TODO(dmu) CRITICAL: Restrict any changes to order other than status, because corresponding updates to wallet
    #                     balances is not supported yet

    def get_queryset(self):
        queryset = super().get_queryset()

        if self.request.method in UPDATE_METHODS:
            queryset = queryset.with_advisory_xact_lock(ORDER_PROCESSING_LOCK_ID)
        else:
            queryset = queryset.select_related('asset_pair__primary_currency', 'asset_pair__secondary_currency')

        return queryset

    @action(detail=False, methods=['get'], permission_classes=[AllowAny], url_path='book')
    def book(self, request):
        # TODO(dmu) HIGH: Move to a dedicated endpoint, so regular DRF filtering can be used
        asset_pair_id = request.query_params.get('asset_pair')
        # TODO(dmu) MEDIUM: Remove support for `primary_currency` and `secondary_currency`
        primary_currency_id = request.query_params.get('primary_currency')
        secondary_currency_id = request.query_params.get('secondary_currency')

        if asset_pair_id:
            if primary_currency_id or secondary_currency_id:
                return Response(
                    {
                        'error': 'Either asset_pair or primary_currency and secondary_currency parameters must be provided'
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )  # noqa: E126
        elif not primary_currency_id or not secondary_currency_id:
            # TODO(dmu) MEDIUM: Mimic DRF format error response
            return Response(
                {'error': 'Both primary_currency and secondary_currency parameters are required'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        else:
            asset_pair = AssetPair.objects.get_or_none(
                primary_currency_id=primary_currency_id, secondary_currency_id=secondary_currency_id
            )
            if not asset_pair:
                return Response(
                    {'error': 'Asset pair for primary_currency and secondary_currency not found'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            asset_pair_id = asset_pair.id

        filter_kwargs = {'asset_pair_id': asset_pair_id, 'status__in': UNFILLED_STATUSES}
        orders = ExchangeOrder.objects.select_related('asset_pair__primary_currency', 'asset_pair__secondary_currency')
        buy_orders = orders.filter(side=ExchangeOrderSide.BUY.value, **filter_kwargs).order_by('-price')[
            :50
        ]  # TODO(dmu) MEDIUM: Unhardcode in favor of `limit` query parameter
        sell_orders = orders.filter(side=ExchangeOrderSide.SELL.value, **filter_kwargs).order_by('price')[
            :50
        ]  # TODO(dmu) MEDIUM: Unhardcode in favor of `limit` query parameter
        return Response(
            {
                'sell_orders': ExchangeOrderReadSerializer(sell_orders, many=True).data,
                'buy_orders': ExchangeOrderReadSerializer(buy_orders, many=True).data,
            }
        )

    @action(detail=False, methods=['get'], filterset_class=None, pagination_class=None, url_path='reserved')
    def reserved(self, request):
        # What the open orders of the member hold: these coins have left the wallets, but still belong to the member
        reserved = get_reserved_amounts(request.user)
        return Response(
            [{'currency': currency_id, **item} for currency_id, item in sorted(reserved.items())],
        )

    def create(self, request, *args, **kwargs):
        assert transaction.get_connection().in_atomic_block, "Ensure `'ATOMIC_REQUESTS': True`"
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        data = ExchangeOrderReadSerializer(serializer.instance, context=self.get_serializer_context()).data
        return Response(data, status=status.HTTP_201_CREATED, headers=self.get_success_headers(data))

    def update(self, request, *args, **kwargs):
        assert transaction.get_connection().in_atomic_block, "Ensure `'ATOMIC_REQUESTS': True`"
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)

        if getattr(instance, '_prefetched_objects_cache', None):
            instance._prefetched_objects_cache = {}

        data = ExchangeOrderReadSerializer(serializer.instance, context=self.get_serializer_context()).data
        return Response(data)
