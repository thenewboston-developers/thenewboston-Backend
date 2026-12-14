import logging
from contextlib import contextmanager

from django.db import IntegrityError
from django.db.models import Count, IntegerField, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce, Left
from django.shortcuts import get_object_or_404
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import NotAuthenticated, PermissionDenied
from rest_framework.filters import OrderingFilter
from rest_framework.generics import ListAPIView
from rest_framework.mixins import ListModelMixin, RetrieveModelMixin
from rest_framework.permissions import AllowAny, IsAuthenticated, IsAuthenticatedOrReadOnly
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import GenericViewSet

from thenewboston.general.pagination import CustomPageNumberPagination
from thenewboston.users.models import User

from . import services
from .filters import BountyFilter
from .models import (
    ApplicationStatus,
    Bounty,
    BountyApplication,
    BountyEscrow,
    BountyEvent,
    BountyLedgerEntry,
    BountyStatus,
    EscrowStatus,
    LedgerEntryType,
)
from .serializers import (
    ActionSerializer,
    ApplicationCreateSerializer,
    ApplicationSerializer,
    BountyCreateSerializer,
    BountyDetailSerializer,
    BountyDraftSerializer,
    BountyListSerializer,
    DisputeOpenSerializer,
    EarningSerializer,
    EventSerializer,
    MyApplicationSerializer,
    ReasonActionSerializer,
    RevisionSerializer,
    SubmissionCreateSerializer,
)

logger = logging.getLogger(__name__)

DESCRIPTION_PREVIEW_LENGTH = 280
# Long text a list does not show
LIST_DEFERRED_FIELDS = ('description', 'acceptance_criteria', 'additional_instructions')


class MarketplacePagination(CustomPageNumberPagination):
    max_page_size = 50


@contextmanager
def conflicts_as_409():
    """A unique constraint that fires means a concurrent request won the race. Nothing of this request was kept."""
    try:
        yield
    except IntegrityError as error:
        logger.warning('Marketplace request lost a race: %s', error)
        raise services.MarketplaceConflict(
            'Another request changed this bounty at the same time. Refresh it and try again.'
        ) from error


def _application_count():
    active = BountyApplication.objects.filter(
        bounty=OuterRef('pk'), status__in=[ApplicationStatus.PENDING, ApplicationStatus.ACCEPTED]
    )
    return Coalesce(
        Subquery(active.order_by().values('bounty').annotate(count=Count('id')).values('count')[:1]),
        0,
        output_field=IntegerField(),
    )


def bounty_list_queryset():
    return (
        Bounty.objects.select_related('creator', 'developer', 'escrow')
        .defer(*LIST_DEFERRED_FIELDS)
        .annotate(
            application_count=_application_count(),
            description_preview=Left('description', DESCRIPTION_PREVIEW_LENGTH),
        )
    )


def bounty_detail_queryset():
    return (
        Bounty.objects.select_related('creator', 'developer', 'escrow', 'dispute__opened_by')
        .prefetch_related('submissions__developer')
        .annotate(
            application_count=_application_count(),
            description_preview=Left('description', DESCRIPTION_PREVIEW_LENGTH),
        )
    )


def visible_bounties(queryset, user):
    """Published bounties are public. Drafts, including cancelled ones, are visible to their creator and staff."""
    if user.is_authenticated and user.is_staff:
        return queryset
    visible = Q(published_at__isnull=False)
    if user.is_authenticated:
        visible |= Q(creator_id=user.pk)
    return queryset.filter(visible)


def is_participant(bounty, user):
    return user.is_authenticated and (user.is_staff or user.pk in (bounty.creator_id, bounty.developer_id))


def detail_response(request, bounty_id, response_status=status.HTTP_200_OK):
    bounty = bounty_detail_queryset().get(pk=bounty_id)
    user = request.user
    viewer_application = None
    if user.is_authenticated and user.pk != bounty.creator_id:
        viewer_application = (
            BountyApplication.objects.filter(bounty=bounty, applicant=user).order_by('-created_date', '-id').first()
        )
    context = {
        'is_participant': is_participant(bounty, user),
        'request': request,
        'viewer_application': viewer_application,
    }
    return Response(BountyDetailSerializer(bounty, context=context).data, status=response_status)


class BountyViewSet(ListModelMixin, RetrieveModelMixin, GenericViewSet):
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_class = BountyFilter
    http_method_names = ['get', 'post', 'patch', 'head', 'options']
    ordering = ('-published_at', '-id')
    ordering_fields = ('application_deadline', 'created_date', 'published_at', 'reward')
    pagination_class = MarketplacePagination
    permission_classes = [IsAuthenticatedOrReadOnly]
    serializer_class = BountyListSerializer

    def get_queryset(self):
        if self.action == 'list':
            queryset = bounty_list_queryset().filter(published_at__isnull=False)
            # The marketplace shows open bounties unless asked for others
            if 'status' not in self.request.query_params:
                queryset = queryset.filter(status=BountyStatus.OPEN)
            return queryset
        # Detail actions only need the row to check visibility; responses load their own queryset
        return visible_bounties(Bounty.objects.all(), self.request.user)

    def create(self, request):
        serializer = BountyCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        request_id = data.pop('request_id')
        with conflicts_as_409():
            bounty = services.create_draft(actor=request.user, request_id=request_id, data=data)
        return detail_response(request, bounty.pk, status.HTTP_201_CREATED)

    def retrieve(self, request, pk=None):
        return detail_response(request, self.get_object().pk)

    def partial_update(self, request, pk=None):
        bounty = self.get_object()
        serializer = BountyDraftSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        services.update_draft(bounty_id=bounty.pk, actor=request.user, data=dict(serializer.validated_data))
        return detail_response(request, bounty.pk)

    def _run(self, request, serializer_class, service, **kwargs):
        bounty = self.get_object()
        serializer = serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        with conflicts_as_409():
            service(bounty_id=bounty.pk, actor=request.user, **kwargs, **serializer.validated_data)
        return detail_response(request, bounty.pk)

    @action(detail=True, methods=['post'])
    def publish(self, request, pk=None):
        return self._run(request, ActionSerializer, services.publish)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        return self._run(request, ReasonActionSerializer, services.cancel)

    @action(detail=True, methods=['post'])
    def apply(self, request, pk=None):
        bounty = self.get_object()
        serializer = ApplicationCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        request_id = data.pop('request_id')
        with conflicts_as_409():
            application = services.apply(bounty_id=bounty.pk, actor=request.user, request_id=request_id, data=data)
        return Response(ApplicationSerializer(application, context={'request': request}).data, status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def submit(self, request, pk=None):
        bounty = self.get_object()
        serializer = SubmissionCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        request_id, expected_version = data.pop('request_id'), data.pop('expected_version')
        with conflicts_as_409():
            services.submit_work(
                bounty_id=bounty.pk,
                actor=request.user,
                request_id=request_id,
                expected_version=expected_version,
                data=data,
            )
        return detail_response(request, bounty.pk)

    @action(detail=True, methods=['post'], url_path='request-revision')
    def request_revision(self, request, pk=None):
        return self._run(request, RevisionSerializer, services.request_revision)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        return self._run(request, ActionSerializer, services.approve)

    @action(detail=True, methods=['post'])
    def abandon(self, request, pk=None):
        return self._run(request, ReasonActionSerializer, services.abandon)

    @action(detail=True, methods=['post'])
    def dispute(self, request, pk=None):
        return self._run(request, DisputeOpenSerializer, services.dispute)

    @action(detail=True, methods=['get'])
    def events(self, request, pk=None):
        bounty = self.get_object()
        if not request.user.is_authenticated:
            raise NotAuthenticated()
        if not is_participant(bounty, request.user):
            raise PermissionDenied('Only the creator, the developer and staff can see the history of a bounty.')
        events = BountyEvent.objects.filter(bounty=bounty).select_related('actor', 'ledger_entry')
        page = self.paginate_queryset(events)
        return self.get_paginated_response(EventSerializer(page, many=True, context={'request': request}).data)


class BountyApplicationViewSet(ListModelMixin, GenericViewSet):
    """Applications to one bounty. The creator and staff see all of them; anyone else sees only their own."""

    pagination_class = MarketplacePagination
    permission_classes = [IsAuthenticated]
    serializer_class = ApplicationSerializer

    def get_bounty(self):
        if not hasattr(self, '_bounty'):
            self._bounty = get_object_or_404(
                visible_bounties(Bounty.objects.all(), self.request.user), pk=self.kwargs['bounty_id']
            )
        return self._bounty

    def get_queryset(self):
        bounty = self.get_bounty()
        user = self.request.user
        queryset = BountyApplication.objects.filter(bounty=bounty).select_related('applicant')
        if not (user.is_staff or user.pk == bounty.creator_id):
            queryset = queryset.filter(applicant=user)
        if statuses := self.request.query_params.get('status'):
            queryset = queryset.filter(status__in=set(statuses.split(',')) & set(ApplicationStatus.values))
        return queryset.order_by('created_date', 'id')

    def _application_response(self, application):
        return Response(ApplicationSerializer(application, context={'request': self.request}).data)

    @action(detail=True, methods=['post'])
    def accept(self, request, bounty_id=None, pk=None):
        application = self.get_object()
        serializer = ActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with conflicts_as_409():
            services.accept_application(
                bounty_id=application.bounty_id,
                application_id=application.pk,
                actor=request.user,
                **serializer.validated_data,
            )
        return detail_response(request, application.bounty_id)

    @action(detail=True, methods=['post'])
    def reject(self, request, bounty_id=None, pk=None):
        application = self.get_object()
        application = services.reject_application(
            bounty_id=application.bounty_id, application_id=application.pk, actor=request.user
        )
        return self._application_response(application)

    @action(detail=True, methods=['post'])
    def withdraw(self, request, bounty_id=None, pk=None):
        application = self.get_object()
        application = services.withdraw_application(
            bounty_id=application.bounty_id, application_id=application.pk, actor=request.user
        )
        return self._application_response(application)


def _statuses(request, allowed):
    if statuses := request.query_params.get('status'):
        return [item for item in dict.fromkeys(statuses.split(',')) if item in allowed]
    return None


class MyBountiesView(ListAPIView):
    """Bounties the member created, drafts included."""

    pagination_class = MarketplacePagination
    permission_classes = [IsAuthenticated]
    serializer_class = BountyListSerializer

    def get_queryset(self):
        queryset = bounty_list_queryset().filter(creator=self.request.user)
        if (statuses := _statuses(self.request, BountyStatus.values)) is not None:
            queryset = queryset.filter(status__in=statuses)
        return queryset.order_by('-created_date', '-id')


class MyWorkView(ListAPIView):
    """Bounties the member was selected to work on."""

    pagination_class = MarketplacePagination
    permission_classes = [IsAuthenticated]
    serializer_class = BountyListSerializer

    def get_queryset(self):
        queryset = bounty_list_queryset().filter(developer=self.request.user)
        if (statuses := _statuses(self.request, BountyStatus.values)) is not None:
            queryset = queryset.filter(status__in=statuses)
        return queryset.order_by('-assigned_at', '-id')


class MyApplicationsView(ListAPIView):
    pagination_class = MarketplacePagination
    permission_classes = [IsAuthenticated]
    serializer_class = MyApplicationSerializer

    def get_queryset(self):
        queryset = BountyApplication.objects.filter(applicant=self.request.user).select_related(
            'applicant', 'bounty__creator'
        )
        if (statuses := _statuses(self.request, ApplicationStatus.values)) is not None:
            queryset = queryset.filter(status__in=statuses)
        return queryset.order_by('-created_date', '-id')


class MyEarningsView(ListAPIView):
    """Rewards paid to the member, read from the settlement receipts."""

    pagination_class = MarketplacePagination
    permission_classes = [IsAuthenticated]
    serializer_class = EarningSerializer

    def get_queryset(self):
        return (
            BountyLedgerEntry.objects.filter(entry_type=LedgerEntryType.PAYOUT, wallet__owner=self.request.user)
            .select_related('bounty')
            .order_by('-created_date', '-id')
        )


def _counts(queryset):
    return dict(queryset.order_by().values_list('status').annotate(count=Count('id')))


class MySummaryView(APIView):
    """Totals for the member's dashboards, in a fixed number of queries."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        escrow = BountyEscrow.objects.filter(bounty__creator=user).aggregate(
            outstanding=Sum('amount', filter=Q(status=EscrowStatus.HELD), default=0),
            total_funded=Sum('amount', default=0),
        )
        earned = BountyLedgerEntry.objects.filter(entry_type=LedgerEntryType.PAYOUT, wallet__owner=user).aggregate(
            completed=Count('id'), total=Sum('amount', default=0)
        )
        return Response(
            {
                'applications': _counts(BountyApplication.objects.filter(applicant=user)),
                'created': {
                    'counts': _counts(Bounty.objects.filter(creator=user)),
                    'outstanding_escrow': escrow['outstanding'],
                    'total_funded': escrow['total_funded'],
                },
                'work': {
                    'completed': earned['completed'],
                    'counts': _counts(Bounty.objects.filter(developer=user)),
                    'total_earned': earned['total'],
                },
            }
        )


class ContributorView(APIView):
    """A member's public marketplace record, from settled receipts only. No ratings or rankings."""

    permission_classes = [AllowAny]

    def get(self, request, user_id):
        user = get_object_or_404(User.objects.only('id'), pk=user_id)
        payouts = BountyLedgerEntry.objects.filter(entry_type=LedgerEntryType.PAYOUT, wallet__owner=user)
        earned = payouts.aggregate(completed=Count('id'), total=Sum('amount', default=0))
        created = BountyLedgerEntry.objects.filter(bounty__creator=user).aggregate(
            funded=Count('id', filter=Q(entry_type=LedgerEntryType.FUNDING)),
            paid_out=Count('id', filter=Q(entry_type=LedgerEntryType.PAYOUT)),
        )
        recent = payouts.select_related('bounty').order_by('-created_date', '-id')[:5]
        return Response(
            {
                'bounties_completed': earned['completed'],
                'bounties_funded': created['funded'],
                'bounties_paid_out': created['paid_out'],
                'recent_contributions': EarningSerializer(recent, many=True).data,
                'total_earned': earned['total'],
                'user_id': user.pk,
            }
        )
