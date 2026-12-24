from django.urls import re_path

from . import war_views as views

urlpatterns = [
    re_path(r'^alliance-wars/?$', views.wars),
    re_path(r'^alliance-wars/(?P<war_id>[^/]+)/?$', views.war_detail),
    re_path(r'^alliance-wars/(?P<war_id>[^/]+)/battles/?$', views.war_battles),
    re_path(r'^war-battles/current/?$', views.battle_current),
    re_path(r'^war-battles/(?P<battle_id>[^/]+)/?$', views.battle_detail),
    re_path(r'^war-battles/(?P<battle_id>[^/]+)/plan/?$', views.battle_plan),
    re_path(r'^war-battles/(?P<battle_id>[^/]+)/draft/?$', views.battle_draft),
    re_path(r'^war-battles/(?P<battle_id>[^/]+)/concede/?$', views.battle_concede),
]
