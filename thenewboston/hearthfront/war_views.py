"""Authenticated transport for isolated alliance war battles."""

from . import alliance_wars
from .views import endpoint


@endpoint(('POST',))
def wars(request):
    return alliance_wars.declare_war(request.player, request.data.get('defender_id'))


@endpoint()
def war_detail(request, war_id):
    return alliance_wars.get_war(request.player, war_id)


@endpoint(('POST',))
def war_battles(request, war_id):
    return alliance_wars.start_battle(request.player, war_id, request.data.get('target_player_id'))


@endpoint()
def battle_current(request):
    return {'match': alliance_wars.get_battle(request.player)}


@endpoint()
def battle_detail(request, battle_id):
    return alliance_wars.get_battle(request.player, battle_id)


@endpoint(('POST',))
def battle_plan(request, battle_id):
    return alliance_wars.submit_plan(request.player, battle_id, request.data)


@endpoint(('POST',))
def battle_draft(request, battle_id):
    return alliance_wars.submit_plan(request.player, battle_id, request.data, draft=True)


@endpoint(('POST',))
def battle_concede(request, battle_id):
    return alliance_wars.concede_battle(request.player, battle_id)
