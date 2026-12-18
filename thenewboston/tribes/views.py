from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from rest_framework import serializers
from rest_framework.exceptions import NotAuthenticated, PermissionDenied
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import career
from .membership import invite_candidates
from .models import Tournament
from .prices import price_board
from .rules import catalog
from .services import (
    activity_page,
    check_attack,
    check_removal,
    check_transfer,
    get_plot,
    get_state,
    mark_messages_read,
    messages_page,
    perform_action,
    set_emblem,
    tournament_summary,
    trades_page,
    upload_message_image,
)


def _query_id(request, key, *, optional=False):
    if optional and key not in request.query_params:
        return None
    return serializers.IntegerField(min_value=1).run_validation(request.query_params.get(key))


class CatalogView(APIView):
    permission_classes = (AllowAny,)

    def get(self, request):
        return Response(catalog())


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class StateView(APIView):
    permission_classes = (AllowAny,)

    def get(self, request):
        return Response(
            get_state(
                user=request.user,
                tournament_id=request.query_params.get('tournament_id'),
                request=request,
                map_version=request.query_params.get('map_version'),
            )
        )


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class TournamentsView(APIView):
    permission_classes = (AllowAny,)

    def get(self, request):
        before = _query_id(request, 'before', optional=True)
        # The scheduler and gameplay requests advance tournaments. Directory polls should
        # read the last committed summary without waiting for gameplay locks.
        query = (
            Tournament.objects.filter(gameplay_retired_at__isnull=True)
            .only('title', 'cover_image', 'status', 'starts_at', 'ends_at', 'max_players')
            .annotate(
                player_count=Count('participants'),
                viewer_count=Count('participants', filter=Q(participants__user_id=request.user.pk)),
            )
            .order_by('-id')
        )
        if before is not None:
            query = query.filter(pk__lt=before)
        return Response(
            [
                tournament_summary(row, request, player_count=row.player_count, is_participant=bool(row.viewer_count))
                for row in query[:100]
            ]
        )


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class PlotView(APIView):
    permission_classes = (AllowAny,)

    def get(self, request, plot_id):
        tournament_id = _query_id(request, 'tournament_id')
        return Response(get_plot(request.user, tournament_id, plot_id, request=request))


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class ActionView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        try:
            state = perform_action(request.user, request.data, request)
        except PermissionDenied as exc:
            # Authentication is checked before this view. This marker means the
            # command itself was definitively rejected after receipt lookup, so
            # clients may clear its durable retry without confusing an expired
            # session with an unknown financial result.
            return Response({'detail': str(exc.detail), 'code': 'tribes_action_forbidden'}, status=403)
        return Response(state)


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class AttackCheckView(APIView):
    """The exact result of a proposed attack against the plot as it stands now."""

    permission_classes = (IsAuthenticated,)

    def post(self, request):
        return Response(check_attack(request.user, request.data))


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class TransferCheckView(APIView):
    """Whether a transfer_items action would go through now. Nothing moves."""

    permission_classes = (IsAuthenticated,)

    def post(self, request):
        return Response(check_transfer(request.user, request.data))


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class InviteCandidatesView(APIView):
    """Players a leader can find by username to invite, each marked with whether an invitation can be sent now."""

    permission_classes = (IsAuthenticated,)

    def get(self, request):
        tournament_id = _query_id(request, 'tournament_id')
        query = serializers.CharField(allow_blank=True, max_length=150, trim_whitespace=True).run_validation(
            request.query_params.get('q', '')
        )
        return Response(invite_candidates(request.user, tournament_id, query, request))


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class RemovalCheckView(APIView):
    """What a remove_member action would stop, return and destroy now. Nothing changes."""

    permission_classes = (IsAuthenticated,)

    def post(self, request):
        return Response(check_removal(request.user, request.data))


class TournamentImageSerializer(serializers.Serializer):
    image = serializers.ImageField()
    tournament_id = serializers.IntegerField(min_value=1)


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class EmblemView(APIView):
    parser_classes = (MultiPartParser,)
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        serializer = TournamentImageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(set_emblem(request.user, request=request, **serializer.validated_data))


class ActivityView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        tournament_id = _query_id(request, 'tournament_id')
        before = _query_id(request, 'before', optional=True)
        return Response(activity_page(request.user, tournament_id, before, request))


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class TradesView(APIView):
    """The public log of a tournament's market: every filled listing, newest first."""

    permission_classes = (AllowAny,)

    def get(self, request):
        tournament_id = _query_id(request, 'tournament_id')
        before = _query_id(request, 'before', optional=True)
        return Response(trades_page(tournament_id, before, request))


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class PricesView(APIView):
    """What every good last traded for on a tournament's market, how that moved, and its price history."""

    permission_classes = (AllowAny,)

    def get(self, request):
        tournament_id = _query_id(request, 'tournament_id')
        return Response(price_board(tournament_id))


class MessagesView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        tournament_id = _query_id(request, 'tournament_id')
        before = _query_id(request, 'before', optional=True)
        tribe_id = _query_id(request, 'tribe_id', optional=True)
        return Response(messages_page(request.user, tournament_id, before, request, tribe_id))


class MessageImageView(APIView):
    """Upload of one picture for a chat message that is about to be sent.

    The returned id is then listed in `image_ids` of the `message` action. Pictures are uploaded one request at a
    time, so the size of a request does not grow with the number of pictures of the message.
    """

    parser_classes = (MultiPartParser,)
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        serializer = TournamentImageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(upload_message_image(request.user, request=request, **serializer.validated_data), status=201)


class MessagesReadSerializer(serializers.Serializer):
    tournament_id = serializers.IntegerField(min_value=1)
    tribe_id = serializers.IntegerField(min_value=1)
    message_id = serializers.IntegerField(min_value=1)


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class MessagesReadView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        serializer = MessagesReadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(mark_messages_read(request.user, request=request, **serializer.validated_data))


class CareerView(APIView):
    """A player's career in Tribes: their level, lifetime totals and every finished tournament behind them.

    It is public, as a finished tournament's results are. Without `user_id` it is the signed-in player's own.
    """

    permission_classes = (AllowAny,)

    def get(self, request):
        user_id = _query_id(request, 'user_id', optional=True)
        if user_id is None:
            if not request.user.is_authenticated:
                raise NotAuthenticated()
            user = request.user
        else:
            user = get_object_or_404(get_user_model(), pk=user_id)
        return Response(career.overview(user, request))


class LeaderboardView(APIView):
    """The players of Tribes ranked by one figure of their careers, over all time or the last thirty days."""

    permission_classes = (AllowAny,)

    def get(self, request):
        period = serializers.ChoiceField(choices=list(career.PERIODS)).run_validation(
            request.query_params.get('period', 'all')
        )
        sort = serializers.ChoiceField(choices=list(career.SORTS)).run_validation(
            request.query_params.get('sort', 'xp')
        )
        limit = serializers.IntegerField(min_value=1, max_value=career.LISTED).run_validation(
            request.query_params.get('limit', career.LISTED)
        )
        user_id = request.user.pk if request.user.is_authenticated else None
        return Response(career.board(period, sort, user_id, limit, request))
