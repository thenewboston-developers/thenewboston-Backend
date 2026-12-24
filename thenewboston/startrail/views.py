import re
import time as clock
from datetime import UTC, date, datetime, time, timedelta

from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from .models import StartrailResult
from .rules import MAX_SEED, MOVE_BUDGET, RULES_VERSION, RouteError, daily_seed, make_board, score_route
from .services import claim_reward, personal_best, reward_summary, save_result


class ReadThrottle(UserRateThrottle):
    rate = '120/min'
    scope = 'startrail_read'
    timer = staticmethod(clock.time)


class ResultThrottle(UserRateThrottle):
    rate = '60/min'
    scope = 'startrail_results'
    timer = staticmethod(clock.time)


def today_utc():
    return timezone.now().astimezone(UTC).date()


def parse_date(value, *, submission=False):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValidationError({'date': 'Use a date in YYYY-MM-DD format.'})
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise ValidationError({'date': 'Enter a valid calendar date.'}) from None
    today = today_utc()
    earliest = today - timedelta(days=1 if submission else 365)
    if not earliest <= day <= today:
        message = 'Save scores for today or yesterday only.' if submission else 'Choose today or the previous 365 days.'
        raise ValidationError({'date': message})
    return day


def query_params(request, allowed):
    for key in request.query_params:
        if key not in allowed or len(request.query_params.getlist(key)) != 1:
            raise ValidationError({'query': 'Use each supported query parameter at most once.'})
    return request.query_params


def private_response(data):
    response = Response(data)
    response['Cache-Control'] = 'private, no-store'
    return response


class StartrailBoardView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ReadThrottle]

    def get(self, request):
        params = query_params(request, {'date', 'seed'})
        if 'date' in params and 'seed' in params:
            raise ValidationError({'query': 'Choose a daily date or a practice seed.'})
        if 'seed' in params:
            raw_seed = params['seed']
            if not re.fullmatch(r'\d{1,10}', raw_seed) or int(raw_seed) > MAX_SEED:
                raise ValidationError({'seed': 'Use an integer from 0 to 4294967295.'})
            seed = int(raw_seed)
            return private_response(
                {
                    **make_board(seed),
                    'id': f'practice-v{RULES_VERSION}-{seed}',
                    'mode': 'practice',
                    'date': None,
                    'next_daily_at': None,
                    'personal_best': None,
                    'reward': reward_summary(request.user, None),
                }
            )
        day = parse_date(params['date']) if 'date' in params else today_utc()
        best = personal_best(request.user, day)
        return private_response(
            {
                **make_board(daily_seed(day)),
                'id': f'daily-v{RULES_VERSION}-{day.isoformat()}',
                'mode': 'daily',
                'date': day.isoformat(),
                'next_daily_at': datetime.combine(today_utc() + timedelta(days=1), time.min, tzinfo=UTC).isoformat(),
                'personal_best': best,
                'reward': reward_summary(request.user, day, best),
            }
        )


class StrictIntegerField(serializers.IntegerField):
    def to_internal_value(self, data):
        if type(data) is not int:
            self.fail('invalid')
        return super().to_internal_value(data)


class ResultSerializer(serializers.Serializer):
    date = serializers.CharField(max_length=10)
    rules_version = StrictIntegerField(min_value=RULES_VERSION, max_value=RULES_VERSION)
    path = serializers.ListField(
        child=StrictIntegerField(min_value=0, max_value=35), min_length=2, max_length=MOVE_BUDGET + 1
    )

    def to_internal_value(self, data):
        if isinstance(data, dict) and data.keys() - self.fields.keys():
            raise ValidationError({'body': 'Send only date, rules_version, and path.'})
        return super().to_internal_value(data)


class StartrailResultView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ResultThrottle]

    def post(self, request):
        query_params(request, set())
        serializer = ResultSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        day = parse_date(values['date'], submission=True)
        try:
            score = score_route(make_board(daily_seed(day)), values['path'])
        except RouteError as error:
            raise ValidationError({'path': str(error)}) from error
        return private_response(save_result(request.user, day, values['path'], score))


class StartrailRewardView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ResultThrottle]

    def post(self, request):
        query_params(request, set())
        if not isinstance(request.data, dict) or set(request.data) != {'date'}:
            raise ValidationError({'body': 'Send only the daily date.'})
        day = parse_date(request.data['date'], submission=True)
        return private_response(claim_reward(request.user, day))


class StartrailLeaderboardView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ReadThrottle]

    def get(self, request):
        params = query_params(request, {'date'})
        day = parse_date(params['date']) if 'date' in params else today_utc()
        # The final user ID only keeps tied rows stable on screen. It never
        # breaks a score tie or introduces a completion-speed advantage.
        results = (
            StartrailResult.objects.filter(date=day, rules_version=RULES_VERSION)
            .values('user_id', 'user__username', 'stars', 'moves')
            .order_by('-stars', 'moves', 'user_id')[:20]
        )
        entries = []
        previous = None
        rank = 0
        for position, result in enumerate(results, start=1):
            score = (result['stars'], result['moves'])
            if score != previous:
                rank = position
            entries.append(
                {
                    'rank': rank,
                    'user': {'id': result['user_id'], 'username': result['user__username']},
                    'stars': result['stars'],
                    'moves': result['moves'],
                }
            )
            previous = score
        return private_response(
            {
                'date': day.isoformat(),
                'rules_version': RULES_VERSION,
                'entries': entries,
                'personal_best': personal_best(request.user, day),
            }
        )
