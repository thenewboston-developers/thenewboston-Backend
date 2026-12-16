from django.urls import path

from .views import (
    ActionView,
    ActivityView,
    AttackCheckView,
    CatalogView,
    EmblemView,
    InviteCandidatesView,
    MessageImageView,
    MessagesReadView,
    MessagesView,
    PlotView,
    PricesView,
    RemovalCheckView,
    StateView,
    TournamentsView,
    TradesView,
    TransferCheckView,
)

urlpatterns = [
    path('tribes/catalog', CatalogView.as_view(), name='tribes-catalog'),
    path('tribes/messages', MessagesView.as_view(), name='tribes-messages'),
    path('tribes/messages/read', MessagesReadView.as_view(), name='tribes-messages-read'),
    path('tribes/message-images', MessageImageView.as_view(), name='tribes-message-images'),
    path('tribes/activity', ActivityView.as_view(), name='tribes-activity'),
    path('tribes/trades', TradesView.as_view(), name='tribes-trades'),
    path('tribes/prices', PricesView.as_view(), name='tribes-prices'),
    path('tribes/state', StateView.as_view(), name='tribes-state'),
    path('tribes/plots/<int:plot_id>', PlotView.as_view(), name='tribes-plot'),
    path('tribes/tournaments', TournamentsView.as_view(), name='tribes-tournaments'),
    path('tribes/attacks/check', AttackCheckView.as_view(), name='tribes-attacks-check'),
    path('tribes/actions', ActionView.as_view(), name='tribes-actions'),
    path('tribes/transfers/check', TransferCheckView.as_view(), name='tribes-transfers-check'),
    path('tribes/removals/check', RemovalCheckView.as_view(), name='tribes-removals-check'),
    path('tribes/emblem', EmblemView.as_view(), name='tribes-emblem'),
    path('tribes/invite-candidates', InviteCandidatesView.as_view(), name='tribes-invite-candidates'),
]
