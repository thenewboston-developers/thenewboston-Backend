from django.urls import path

from . import alliance_views as views

urlpatterns = [
    path('alliances', views.directory),
    path('alliances/<uuid:alliance_id>', views.detail),
    path('alliances/<uuid:alliance_id>/request', views.join),
    path('alliances/<uuid:alliance_id>/invite', views.invite),
    path('alliances/<uuid:alliance_id>/requests/<uuid:request_id>', views.resolve_request),
    path('alliances/<uuid:alliance_id>/emblem', views.emblem),
    path('alliances/<uuid:alliance_id>/emblem/<uuid:version>', views.emblem_media),
    path('alliances/<uuid:alliance_id>/leave', views.leave),
    path('alliances/<uuid:alliance_id>/stance', views.stance),
    path('alliances/<uuid:alliance_id>/war-deck', views.war_deck),
    path('alliances/<uuid:alliance_id>/bank', views.bank),
    path('alliances/<uuid:alliance_id>/craft', views.alliance_craft),
    path('crafting', views.workshop),
    path('crafting/supplies', views.supplies),
    path('crafting/projects', views.personal_craft),
]
