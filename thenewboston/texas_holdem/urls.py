from rest_framework.routers import SimpleRouter

from .views import PokerViewSet

router = SimpleRouter(trailing_slash=False, use_regex_path=False)
router.register('texas-holdem/tables', PokerViewSet, basename='texas-holdem-table')
urlpatterns = router.urls
