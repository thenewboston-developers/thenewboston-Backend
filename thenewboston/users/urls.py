from django.urls import include, path
from rest_framework.routers import SimpleRouter

from .views.directory import user_directory
from .views.gaming import GamingAPIView
from .views.stats import StatsAPIView
from .views.user import UserViewSet
from .views.user_search import discover_users, user_search

router = SimpleRouter(trailing_slash=False)
router.register('users', UserViewSet)

urlpatterns = [
    # Keep named user routes before router.urls so they are not matched as users/<pk>.
    path('users/directory', user_directory, name='user-directory'),
    path('users/discover', discover_users, name='user-discover'),
    path('users/search', user_search, name='user-search'),
    path('', include(router.urls)),
    path('user/<int:user_id>/games', GamingAPIView.as_view(), name='user-games'),
    path('user/<int:user_id>/stats', StatsAPIView.as_view(), name='user-stats'),
]
