import re

from django.db.models import Case, When
from django.db.models.functions import Lower
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from ..models import User
from ..serializers.user import UserDiscoverySerializer, UserReadSerializer
from ..validators import username_validator


class UserDiscoveryThrottle(UserRateThrottle):
    scope = 'user_discovery'
    rate = '120/minute'


@api_view(['GET'])
@permission_classes([AllowAny])
@throttle_classes([UserDiscoveryThrottle])
def discover_users(request):
    """Find public profiles without exposing the authenticated user picker's full response."""
    query = request.query_params.get('q', '').strip().removeprefix('@').strip()
    if not username_validator.min_length <= len(query) <= username_validator.max_length:
        return Response([])
    if not re.fullmatch(r'[a-zA-Z0-9_]+', query):
        return Response([])

    rank = Case(
        When(username__iexact=query, then=0),
        When(username__istartswith=query, then=1),
        default=2,
    )
    users = (
        User.objects.filter(is_active=True, username__icontains=query)
        .only(*UserDiscoverySerializer.Meta.fields)
        .order_by(rank, Lower('username'), 'pk')[:10]
    )
    return Response(UserDiscoverySerializer(users, many=True, context={'request': request}).data)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def user_search(request):
    if not (query := request.GET.get('q', '').strip()):
        return Response({'error': 'Query parameter "q" is required'}, status=status.HTTP_400_BAD_REQUEST)

    users = (
        User.objects.filter(username__istartswith=query).select_related('connect_five_stats').order_by('username')[:10]
    )
    serializer = UserReadSerializer(users, many=True, context={'request': request})
    return Response(serializer.data)
