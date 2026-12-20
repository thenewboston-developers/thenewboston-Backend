from django.db import transaction
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from thenewboston.general.guest_games import GameAccess, guest_session
from thenewboston.general.views.base import CustomGenericViewSet

from .models import PokerTable
from .services import Mode, Room, Status, create_table, get_room, with_members


class CreateSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=Mode.choices)
    opponents = serializers.IntegerField(min_value=1, max_value=5, default=1)
    request_id = serializers.UUIDField()


class ActionSerializer(serializers.Serializer):
    action = serializers.ChoiceField(
        choices=['invite', 'revoke', 'join', 'decline', 'leave', 'deal', 'fold', 'check', 'call', 'raise']
    )
    expected_version = serializers.IntegerField(min_value=1)
    user_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    amount = serializers.IntegerField(min_value=1, required=False)

    def validate(self, attrs):
        if (attrs['action'] in ('invite', 'revoke')) != ('user_id' in attrs):
            raise serializers.ValidationError('Only invitations need a member.')
        if (attrs['action'] == 'raise') != ('amount' in attrs):
            raise serializers.ValidationError('Only raises need an amount.')
        return attrs


class InvitationThrottle(UserRateThrottle):
    scope = 'holdem_invitations'
    rate = '30/hour'


class PokerViewSet(CustomGenericViewSet):
    permission_classes = [GameAccess]
    lookup_value_converter = 'uuid'
    public_read = False
    guest_actions = {'create', 'actions'}

    def finalize_response(self, *args, **kwargs):
        response = super().finalize_response(*args, **kwargs)
        response['Cache-Control'] = 'private, no-store'
        return response

    def get_throttles(self):
        if (
            self.action == 'actions'
            and isinstance(self.request.data, dict)
            and self.request.data.get('action') == 'invite'
        ):
            return [InvitationThrottle()]
        return super().get_throttles()

    def list(self, request):
        user, session = self.get_current_user(), guest_session(request)
        mine = PokerTable.mine(user, session)
        own = [Room(t, user).summary() for t in with_members(mine[:50])]
        available = []
        if user:
            tables = (
                PokerTable.live()
                .filter(mode=Mode.PUBLIC, status__in=[Status.WAITING, Status.COMPLETE])
                .exclude(members__user=user)
                .order_by('-modified_date')
            )
            for table in with_members(tables[:50]):
                room = Room(table, user)
                if room.available:
                    available.append(room.summary())
        return Response({'mine': own, 'open': available})

    @transaction.atomic
    def create(self, request):
        serializer = CreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        room = create_table(self.get_current_user(), guest_session(request), **serializer.validated_data)
        return Response(room.detail(), status=201)

    @transaction.atomic
    def retrieve(self, request, pk=None):
        return Response(get_room(pk, self.get_current_user(), guest_session(request)).detail())

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def actions(self, request, pk=None):
        serializer = ActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        room = get_room(pk, self.get_current_user(), guest_session(request))
        if data.pop('expected_version') != room.table.version:
            # Commit any timeout applied under the lock. The client must review the new state.
            return Response({'detail': 'The table changed. Please try again.'}, status=409)
        room.perform(**data)
        if data['action'] in ('leave', 'decline'):
            return Response(status=204)
        return Response(Room(room.table, room.user).detail())
