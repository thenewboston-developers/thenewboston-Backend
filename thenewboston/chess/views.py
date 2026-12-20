from django.db import transaction
from django.db.models import Q
from rest_framework import serializers, status
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.mixins import ListModelMixin, RetrieveModelMixin
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from thenewboston.general.guest_games import GameAccess, GuestGameResponseMixin, guest_session
from thenewboston.general.views.base import CustomGenericViewSet

from .models import ChessMatch
from .progress import progress_for
from .puzzles import open_puzzle, play_puzzle
from .serializers import MatchActionSerializer, MatchCreateSerializer, MatchMoveSerializer, MatchReadSerializer
from .services import advance_deadlines, create_match, deadline_passed, perform_action


class MatchPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 50


PRIVATE_STATUSES = ['pending', 'cancelled', 'declined', 'expired']


class ChessMatchViewSet(GuestGameResponseMixin, ListModelMixin, RetrieveModelMixin, CustomGenericViewSet):
    permission_classes = [GameAccess]
    guest_actions = {'create', 'move', 'resign', 'rematch'}
    pagination_class = MatchPagination
    serializer_class = MatchReadSerializer
    queryset = ChessMatch.objects.select_related('host', 'guest').all()

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action == 'list':
            queryset = queryset.defer('history', 'moves').prefetch_related('rating_events')
        user = self.request.user
        participants = Q(host_id=user.id) | Q(guest_id=user.id) if user.is_authenticated else Q(pk__in=[])
        if session := guest_session(self.request):
            participants = Q(guest_session=session)
        # The board is public, so anyone can watch a member's started match. Guest games stay with
        # their session, and invitations that never started stay with their participants.
        queryset = queryset.filter(Q(guest_session__isnull=True) | participants)
        queryset = queryset.filter(~Q(status__in=PRIVATE_STATUSES) | participants)
        mine = self.request.query_params.get('mine')
        if mine in {'1', 'true', 'self'}:
            queryset = queryset.filter(participants)
        elif mine == 'exclude':
            queryset = queryset.exclude(participants)
        if statuses := self.request.query_params.get('status'):
            # Unknown values are ignored instead of reaching the database.
            queryset = queryset.filter(status__in=set(statuses.split(',')) & set(ChessMatch.Status.values))
        return queryset

    def get_serializer_context(self):
        return {**super().get_serializer_context(), 'detail': self.action != 'list'}

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        serializer = MatchCreateSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        match = create_match(
            user=request.user if request.user.is_authenticated else None,
            guest_session=guest_session(request),
            **serializer.validated_data,
        )
        match.refresh_from_db()
        return Response(self.get_serializer(match).data, status=status.HTTP_201_CREATED)

    def retrieve(self, request, *args, **kwargs):
        match = self.get_object()
        if deadline_passed(match):
            # Settle a flag that already fell instead of leaving a 0:00 clock on screen until the next sweep.
            with transaction.atomic():
                advance_deadlines(ChessMatch.objects.select_for_update().get(pk=match.pk))
            match = self.get_object()
        return Response(self.get_serializer(match).data)

    @transaction.atomic
    def _perform(self, request, action_name, serializer_class=MatchActionSerializer):
        serializer = serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        # Avoid locking the nullable joined opponent row; serialize on the match itself.
        self.queryset = self.queryset.select_for_update(of=('self',))
        match = perform_action(
            self.get_object(),
            request.user if request.user.is_authenticated else None,
            action_name,
            serializer.validated_data,
            guest_session(request),
        )
        match.refresh_from_db()
        return Response(self.get_serializer(match).data)

    @action(detail=True, methods=['post'])
    def accept(self, request, pk=None):
        return self._perform(request, 'accept')

    @action(detail=True, methods=['post'])
    def decline(self, request, pk=None):
        return self._perform(request, 'decline')

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        return self._perform(request, 'cancel')

    @action(detail=True, methods=['post'])
    def move(self, request, pk=None):
        return self._perform(request, 'move', MatchMoveSerializer)

    @action(detail=True, methods=['post'])
    def resign(self, request, pk=None):
        return self._perform(request, 'resign')

    @action(detail=True, methods=['post'])
    def rematch(self, request, pk=None):
        return self._perform(request, 'rematch')


class OpenPuzzleSerializer(serializers.Serializer):
    next = serializers.BooleanField(default=False)


class PuzzleMoveSerializer(serializers.Serializer):
    ply = serializers.IntegerField(min_value=0)
    move = serializers.RegexField(r'^(?:[a-h][1-8][a-h][1-8][qrbn]?|reveal)$', max_length=6, trim_whitespace=False)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def progress(request):
    return Response(progress_for(request.user), headers={'Cache-Control': 'private, no-store'})


@api_view(['POST'])
@permission_classes([AllowAny])
def puzzle(request):
    serializer = OpenPuzzleSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    return Response(open_puzzle(request.user, guest_session(request), advance=serializer.validated_data['next']))


@api_view(['POST'])
@permission_classes([AllowAny])
def puzzle_move(request, attempt_id):
    serializer = PuzzleMoveSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    return Response(play_puzzle(request.user, guest_session(request), attempt_id, **serializer.validated_data))
