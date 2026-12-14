from django.urls import path
from rest_framework.routers import SimpleRouter

from .views import (
    BountyApplicationViewSet,
    BountyViewSet,
    ContributorView,
    MyApplicationsView,
    MyBountiesView,
    MyEarningsView,
    MySummaryView,
    MyWorkView,
)

router = SimpleRouter(trailing_slash=False)
router.register('marketplace/bounties', BountyViewSet, basename='marketplace-bounty')
router.register(
    r'marketplace/bounties/(?P<bounty_id>[0-9]+)/applications',
    BountyApplicationViewSet,
    basename='marketplace-bounty-application',
)

urlpatterns = [
    path('marketplace/my-applications', MyApplicationsView.as_view(), name='marketplace-my-applications'),
    path('marketplace/my-bounties', MyBountiesView.as_view(), name='marketplace-my-bounties'),
    path('marketplace/my-earnings', MyEarningsView.as_view(), name='marketplace-my-earnings'),
    path('marketplace/my-summary', MySummaryView.as_view(), name='marketplace-my-summary'),
    path('marketplace/my-work', MyWorkView.as_view(), name='marketplace-my-work'),
    path('marketplace/contributors/<int:user_id>', ContributorView.as_view(), name='marketplace-contributor'),
    *router.urls,
]
