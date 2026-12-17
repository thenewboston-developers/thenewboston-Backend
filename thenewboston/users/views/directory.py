from django.db.models import Q
from django.db.models.functions import Lower
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import AllowAny
from rest_framework.throttling import UserRateThrottle

from thenewboston.general.constants import ANONYMOUS_MAX_PAGE_SIZE

from ..models import User
from ..presence import online_user_ids
from ..serializers.user import UserDirectorySerializer


class UserDirectoryPagination(LimitOffsetPagination):
    default_limit = 50
    max_limit = ANONYMOUS_MAX_PAGE_SIZE


class UserDirectoryThrottle(UserRateThrottle):
    scope = 'user_directory'
    rate = '120/minute'


@api_view(['GET'])
@permission_classes([AllowAny])
@throttle_classes([UserDirectoryThrottle])
def user_directory(request):
    """Show all active accounts, with connected users first. With `?online=true`, show only the connected ones."""
    online_ids = online_user_ids()
    # The first directory request can arrive before this browser's socket connects.
    if request.user.is_authenticated and request.user.is_active:
        online_ids.add(request.user.pk)
    online = Q(pk__in=online_ids)
    users = User.objects.filter(is_active=True).only(
        'id', 'username', 'avatar', 'avatar_thumbnail', 'avatar_thumbnail_source'
    )
    if request.query_params.get('online') == 'true':
        users = users.filter(online)
    ordered = users.annotate(is_online=online).order_by('-is_online', Lower('username'), 'pk')
    paginator = UserDirectoryPagination()
    page = paginator.paginate_queryset(ordered, request)
    serializer = UserDirectorySerializer(page, many=True, context={'request': request})
    response = paginator.get_paginated_response(serializer.data)
    response.data['online_count'] = users.filter(online).count()
    return response
