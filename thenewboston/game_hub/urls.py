from django.urls import path
from rest_framework.routers import SimpleRouter

from .invites import GameInviteViewSet
from .views import GamesHubView

router = SimpleRouter(trailing_slash=False, use_regex_path=False)
router.register('games/invites', GameInviteViewSet, basename='game-invite')

urlpatterns = [path('games/hub', GamesHubView.as_view(), name='games-hub'), *router.urls]
