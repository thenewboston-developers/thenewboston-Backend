from django.urls import path

from .views import GamesHubView

urlpatterns = [path('games/hub', GamesHubView.as_view(), name='games-hub')]
