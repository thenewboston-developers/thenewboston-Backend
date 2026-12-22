"""An invite is a single seat. Reading or unfurling a link can never start the clock."""

from datetime import timedelta

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.viewsets import ViewSet

from thenewboston.connect_five.services.challenge import start_invite_match
from thenewboston.general.enums import NotificationType
from thenewboston.notifications.models import Notification
from thenewboston.users.models import User

from .hub import BOARD_SERVICES, public_player
from .models import GameInvite

LIFETIME = timedelta(minutes=15)
TIME_LIMIT_SECONDS = 900
MAX_PENDING = 10


class InviteConflict(APIException):
    status_code = 409
    default_detail = 'This invite is no longer available.'
    default_code = 'invite_unavailable'


class CreateInviteThrottle(UserRateThrottle):
    scope = 'game_invites'
    rate = '30/hour'


class CreateInviteSerializer(serializers.Serializer):
    game = serializers.ChoiceField(choices=[*BOARD_SERVICES, 'connect_five'])


def _preview(invite, request):
    is_host = invite.host_id == request.user.pk
    participant = is_host or (request.user.is_authenticated and invite.accepted_by_id == request.user.pk)
    return {
        'token': str(invite.token),
        'game': invite.game,
        'host': public_player(invite.host, request),
        'expires_at': invite.expires_at,
        'status': invite.status,
        'match_id': invite.match_id if participant else None,
        'is_host': is_host,
        'time_limit_seconds': TIME_LIMIT_SECONDS,
        'rated': invite.game in {'chess', 'connect_five'},
    }


def _start(invite, request):
    # Serialize simultaneous acceptances, including when two people accept one another's invites.
    players = {
        player.pk: player
        for player in User.objects.select_for_update(no_key=True)
        .filter(pk__in=(invite.host_id, request.user.pk), is_active=True)
        .order_by('pk')
    }
    if len(players) != 2 or invite.status != 'pending':
        raise InviteConflict()
    host, opponent = players[invite.host_id], players[request.user.pk]
    if invite.game == 'connect_five':
        return start_invite_match(host=host, opponent=opponent, request=request, time_limit_seconds=TIME_LIMIT_SECONDS)

    # The recipient has already chosen to play. Use both normal game transitions without a stale challenge notice.
    service = BOARD_SERVICES[invite.game]
    match = service.create_match(
        user=host, opponent=opponent, mode='human', time_limit_seconds=TIME_LIMIT_SECONDS, notify_opponent=False
    )
    return service.perform_action(match, opponent, 'accept', {'expected_version': match.version})


class GameInviteViewSet(ViewSet):
    lookup_value_converter = 'uuid'
    queryset = GameInvite.objects.select_related('host').filter(host__is_active=True)

    def get_permissions(self):
        return [] if self.action == 'retrieve' else [IsAuthenticated()]

    def get_throttles(self):
        return [CreateInviteThrottle()] if self.action == 'create' else []

    def finalize_response(self, *args, **kwargs):
        response = super().finalize_response(*args, **kwargs)
        response['Cache-Control'] = 'private, no-store'
        return response

    @transaction.atomic
    def create(self, request):
        serializer = CreateInviteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        host = get_object_or_404(User.objects.select_for_update(no_key=True), pk=request.user.pk, is_active=True)
        now = timezone.now()
        pending = GameInvite.objects.filter(host=host, expires_at__gt=now, cancelled=False, match_id__isnull=True)
        if pending.count() >= MAX_PENDING:
            raise InviteConflict('You have 10 open links. Cancel one or wait for it to expire.')
        invite = GameInvite.objects.create(host=host, expires_at=now + LIFETIME, **serializer.validated_data)
        return Response(_preview(invite, request), status=201)

    def retrieve(self, request, pk=None):
        return Response(_preview(get_object_or_404(self.queryset, pk=pk), request))

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def accept(self, request, pk=None):
        invite = get_object_or_404(self.queryset.select_for_update(of=('self',)), pk=pk)
        if invite.host_id == request.user.pk:
            raise PermissionDenied('You cannot accept your own invite.')
        if invite.accepted_by_id == request.user.pk:
            # A lost HTTP response must not create a second match or a duplicate notification.
            return Response(_preview(invite, request))
        if invite.status != 'pending':
            raise InviteConflict()

        match = _start(invite, request)
        invite.accepted_by = request.user
        invite.match_id = match.pk
        invite.save()
        notice = Notification.objects.create(
            owner_id=invite.host_id,
            payload={
                'notification_type': NotificationType.GAME_INVITE_ACCEPTED.value,
                'game': invite.game,
                'match_id': match.pk,
                'opponent': public_player(request.user),
            },
        )
        transaction.on_commit(notice.stream, robust=True)
        return Response(_preview(invite, request))

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def cancel(self, request, pk=None):
        invite = get_object_or_404(self.queryset.select_for_update(of=('self',)), pk=pk)
        if invite.host_id != request.user.pk:
            raise PermissionDenied('Only the host can cancel this invite.')
        if invite.status not in {'pending', 'cancelled'}:
            raise InviteConflict()
        if not invite.cancelled:
            invite.cancelled = True
            invite.save()
        return Response(_preview(invite, request))
