from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404
from rest_framework.permissions import IsAuthenticatedOrReadOnly
from rest_framework.response import Response
from rest_framework.views import APIView

from ..gaming import gaming_overview


class GamingAPIView(APIView):
    """What a member has played: their Tribes record, their board game results and the casino games they tried."""

    permission_classes = [IsAuthenticatedOrReadOnly]

    def get(self, request, user_id):
        user = get_object_or_404(get_user_model(), id=user_id)
        return Response(gaming_overview(user, request))
