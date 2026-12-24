"""Authenticated alliance and crafting endpoints."""

from . import alliances, crafting
from .views import endpoint


@endpoint(['GET', 'POST'])
def directory(request):
    if request.method == 'GET':
        return alliances.overview(request.player)
    return alliances.create(request.player, request.data.get('name'), request.data.get('description', ''))


@endpoint(['GET'])
def detail(request, alliance_id):
    return alliances.detail(request.player, alliance_id)


@endpoint(['POST'])
def join(request, alliance_id):
    return alliances.request_join(request.player, alliance_id)


@endpoint(['POST'])
def invite(request, alliance_id):
    return alliances.invite(request.player, alliance_id, request.data.get('username'))


@endpoint(['POST'])
def resolve_request(request, alliance_id, request_id):
    return alliances.resolve_request(request.player, alliance_id, request_id, request.data.get('action'))


@endpoint(('POST', 'DELETE'), multipart=True)
def emblem(request, alliance_id):
    if request.method == 'DELETE':
        return alliances.delete_emblem(request.player, alliance_id)
    return alliances.save_emblem(request.player, alliance_id, request.FILES['file'])


@endpoint(('GET', 'HEAD'), public=True)
def emblem_media(request, alliance_id, version):
    return alliances.emblem_response(alliance_id, version, request)


@endpoint(['POST'])
def leave(request, alliance_id):
    return alliances.leave(request.player, alliance_id)


@endpoint(['POST'])
def stance(request, alliance_id):
    return alliances.set_stance(request.player, alliance_id, request.data.get('state'))


@endpoint(['POST'])
def war_deck(request, alliance_id):
    return alliances.update_war_deck(request.player, alliance_id)


@endpoint(['POST'])
def bank(request, alliance_id):
    return alliances.bank(
        request.player,
        alliance_id,
        **{
            key: request.data.get(key, default)
            for key, default in (
                ('direction', None),
                ('kind', None),
                ('amount', 1),
                ('material_id', None),
                ('definition_id', None),
                ('card_id', None),
                ('request_id', None),
            )
        },
    )


@endpoint(['POST'])
def alliance_craft(request, alliance_id):
    return crafting.start_project(
        request.player, request.data.get('recipe_id'), request.data.get('request_id'), alliance_id
    )


@endpoint(['GET'])
def workshop(request):
    return crafting.overview(request.player)


@endpoint(['POST'])
def supplies(request):
    return crafting.buy_supplies(
        request.player, request.data.get('material_id'), request.data.get('amount'), request.data.get('request_id')
    )


@endpoint(['POST'])
def personal_craft(request):
    return crafting.start_project(request.player, request.data.get('recipe_id'), request.data.get('request_id'))
