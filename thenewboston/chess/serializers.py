from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import serializers

from thenewboston.general.guest_games import GUEST_PLAYER, guest_session

from .models import INITIAL_RATING, ChessMatch, ChessRating
from .ratings import match_pool
from .rules import in_check, legal_moves
from .services import player_side, side_user_id


class MatchCreateSerializer(serializers.Serializer):
    request_id = serializers.UUIDField()
    mode = serializers.ChoiceField(choices=['computer', 'human'])
    opponent_id = serializers.PrimaryKeyRelatedField(
        queryset=get_user_model().objects.filter(is_active=True), required=False, source='opponent'
    )
    difficulty = serializers.ChoiceField(choices=['easy', 'normal', 'hard'], default='normal')
    color = serializers.ChoiceField(choices=['black', 'white', 'random'], default='random')
    stake_amount = serializers.IntegerField(min_value=0, max_value=1000000000, default=0)
    time_limit_seconds = serializers.ChoiceField(choices=[300, 600, 900, 1800], default=900)

    def validate(self, attrs):
        if not self.context['request'].user.is_authenticated and attrs['mode'] != 'computer':
            raise serializers.ValidationError('Sign in to challenge another player.')
        if attrs['mode'] == 'human':
            if not attrs.get('opponent'):
                raise serializers.ValidationError({'opponent_id': 'Choose an opponent.'})
            if attrs['opponent'] == self.context['request'].user:
                raise serializers.ValidationError({'opponent_id': 'You cannot challenge yourself.'})
        elif attrs['stake_amount'] or attrs.get('opponent'):
            raise serializers.ValidationError('Computer practice is free and cannot have a human opponent.')
        return attrs


class MatchActionSerializer(serializers.Serializer):
    expected_version = serializers.IntegerField(min_value=1)


class MatchMoveSerializer(MatchActionSerializer):
    # UCI coordinate notation. A promotion must specify the desired piece.
    move = serializers.RegexField(r'^[a-h][1-8][a-h][1-8][qrbn]?$', max_length=5, trim_whitespace=False)


class MatchReadSerializer(serializers.ModelSerializer):
    black = serializers.SerializerMethodField()
    board = serializers.ReadOnlyField(source='position.board')
    computer_name = serializers.SerializerMethodField()
    guest_mode = serializers.SerializerMethodField()
    in_check = serializers.SerializerMethodField()
    legal_moves = serializers.SerializerMethodField()
    ratings = serializers.SerializerMethodField()
    server_time = serializers.SerializerMethodField()
    white = serializers.SerializerMethodField()
    your_side = serializers.SerializerMethodField()

    class Meta:
        model = ChessMatch
        fields = [
            'id',
            'mode',
            'guest_mode',
            'guest_session_id',
            'difficulty',
            'computer_reward',
            'ratings',
            'black',
            'white',
            'computer_name',
            'host_side',
            'your_side',
            'status',
            'stake_amount',
            'prize_pool_total',
            'board',
            'history',
            'moves',
            'in_check',
            'legal_moves',
            'active_side',
            'last_move',
            'move_count',
            'version',
            'time_limit_seconds',
            'clock_black_ms',
            'clock_white_ms',
            'turn_started_at',
            'expires_at',
            'server_time',
            'created_date',
            'finished_at',
            'winner',
            'result_reason',
            'rematch_of',
        ]

    def get_fields(self):
        fields = super().get_fields()
        if not self.context.get('detail'):
            fields.pop('history')
            fields.pop('legal_moves')
            fields.pop('moves')
        return fields

    def _player(self, obj, side):
        if side == obj.host_side and obj.guest_session_id:
            return GUEST_PLAYER
        user = obj.host if side == obj.host_side else obj.guest
        if user is None:
            return None
        avatar = user.avatar.url if user.avatar else None
        if avatar and (request := self.context.get('request')):
            avatar = request.build_absolute_uri(avatar)
        return {'id': user.id, 'username': user.username, 'avatar': avatar}

    def get_black(self, obj):
        return self._player(obj, 'black')

    def get_computer_name(self, obj):
        return 'Computer' if obj.mode == 'computer' else None

    def get_guest_mode(self, obj):
        return bool(obj.guest_session_id)

    def get_in_check(self, obj):
        return in_check(obj.position)

    def get_legal_moves(self, obj):
        return legal_moves(obj.position) if obj.status == 'active' else []

    def get_ratings(self, obj):
        if obj.mode != 'human':
            return None
        pool = match_pool(obj.time_limit_seconds)
        if obj.status == 'finished':
            # Lists prefetch both events. Games completed before ratings launched stay unrated.
            by_player = {
                event.user_id: {'rating': event.after, 'delta': event.delta} for event in obj.rating_events.all()
            }
            if not by_player:
                return None
        elif obj.status in {'active', 'pending'} and self.context.get('detail'):
            ids = [obj.host_id, obj.guest_id]
            current = dict(ChessRating.objects.filter(user_id__in=ids, pool=pool).values_list('user_id', 'rating'))
            by_player = {pk: {'rating': current.get(pk, INITIAL_RATING), 'delta': None} for pk in ids}
        else:
            return None
        return {
            'pool': pool,
            'black': by_player[side_user_id(obj, 'black')],
            'white': by_player[side_user_id(obj, 'white')],
        }

    def get_server_time(self, obj):
        return timezone.now()

    def get_white(self, obj):
        return self._player(obj, 'white')

    def get_your_side(self, obj):
        request = self.context.get('request')
        return player_side(obj, request.user.id, guest_session(request)) if request else None
