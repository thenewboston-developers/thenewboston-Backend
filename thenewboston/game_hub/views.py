from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from thenewboston.general.guest_games import GuestGameResponseMixin

from .hub import games_hub


class GamesHubView(GuestGameResponseMixin, APIView):
    """What the Games page adds to its catalogue: how games are doing, and the visitor's own open matches."""

    permission_classes = [AllowAny]

    def get(self, request):
        response = Response(games_hub(request))
        # The answer names the visitor's own matches, so it must never be kept by a shared cache
        response['Cache-Control'] = 'private, no-store'
        return response
