from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from . import services
from .catalog import COMETS
from .flight import MAX_TAPS, MAX_TICKS


class FlightThrottle(UserRateThrottle):
    scope = 'cometline_flights'
    rate = '30/min'


class FlightSerializer(serializers.Serializer):
    request_id = serializers.UUIDField()
    sky = serializers.DateField()
    taps = serializers.ListField(
        child=serializers.IntegerField(max_value=MAX_TICKS, min_value=0), max_length=MAX_TAPS, min_length=1
    )


class BuyCometSerializer(serializers.Serializer):
    comet = serializers.ChoiceField(choices=list(COMETS))
    price = serializers.IntegerField(min_value=1)


class FlyCometSerializer(serializers.Serializer):
    comet = serializers.ChoiceField(choices=list(COMETS))


@method_decorator(never_cache, name='dispatch')
class TodayView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        return Response(services.today_summary(request))


@method_decorator(never_cache, name='dispatch')
class RecordsView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        return Response(services.records(request))


class FlightsView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [FlightThrottle]

    def post(self, request):
        serializer = FlightSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        flight = services.record_flight(
            user=request.user, day=data['sky'], taps=data['taps'], request_id=data['request_id']
        )
        return Response(
            {
                'coins': flight.coins,
                'coins_paid': flight.coins_paid,
                'score': flight.score,
                'stars': flight.stars,
                'today': services.today_summary(request),
            },
            status=status.HTTP_201_CREATED,
        )


class CometsView(APIView):
    """Buy a comet (POST) or choose one already owned (PUT). Both answer with the member's hangar."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = BuyCometSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        services.buy_comet(user=request.user, **serializer.validated_data)
        return Response(services.hangar(request.user), status=status.HTTP_201_CREATED)

    def put(self, request):
        serializer = FlyCometSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        services.fly_comet(user=request.user, **serializer.validated_data)
        return Response(services.hangar(request.user))
