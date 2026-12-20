from rest_framework.routers import SimpleRouter

from .views import ChessMatchViewSet

router = SimpleRouter(trailing_slash=False)
router.register('chess/matches', ChessMatchViewSet, basename='chess-match')
urlpatterns = router.urls
