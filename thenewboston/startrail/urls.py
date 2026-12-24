from django.urls import path

from .views import StartrailBoardView, StartrailLeaderboardView, StartrailResultView

urlpatterns = [
    path('startrail/board', StartrailBoardView.as_view(), name='startrail-board'),
    path('startrail/results', StartrailResultView.as_view(), name='startrail-results'),
    path('startrail/leaderboard', StartrailLeaderboardView.as_view(), name='startrail-leaderboard'),
]
