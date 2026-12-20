from django.urls import path
from rest_framework.routers import SimpleRouter

from .views import ChessMatchViewSet, progress, puzzle, puzzle_move

router = SimpleRouter(trailing_slash=False)
router.register('chess/matches', ChessMatchViewSet, basename='chess-match')
urlpatterns = [
    *router.urls,
    path('chess/progress', progress, name='chess-progress'),
    path('chess/puzzles', puzzle, name='chess-puzzle'),
    path('chess/puzzles/<int:attempt_id>/move', puzzle_move, name='chess-puzzle-move'),
]
