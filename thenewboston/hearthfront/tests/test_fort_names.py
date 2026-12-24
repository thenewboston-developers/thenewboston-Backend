"""A fort name belongs to its signed-in player, independent of combat state."""

import json
from copy import deepcopy
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.test import Client

from thenewboston.hearthfront import services
from thenewboston.hearthfront.models import Match
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db


@pytest.fixture
def player():
    cache.clear()
    return create_player('keep-owner', 'Woodland!Portrait!4318')


@pytest.fixture
def client(player):
    client = Client()
    client.force_login(player.user)
    return client


def update(client, data, **kwargs):
    return client.patch('/api/hearthfront/me', json.dumps(data), content_type='application/json', **kwargs)


def test_default_name_is_returned_for_existing_site_member():
    owner = create_player('fort-newcomer')
    client = Client()
    client.force_login(owner.user)
    assert client.get('/api/hearthfront/me').json()['fort_name'] == 'The last light keep'


def test_rename_persists_and_returns_full_profile_only_for_the_caller(client, player):
    other = create_player('another-owner', 'Castle!Peaches!8027')
    original = services.me(player)
    response = update(client, {'fort_name': '  Chloé’s  Moonlit Keep 🏰  '})
    assert response.status_code == 200
    renamed = response.json()
    assert renamed == {**original, 'fort_name': 'Chloé’s  Moonlit Keep 🏰'}
    player.refresh_from_db()
    other.refresh_from_db()
    assert player.fort_name == renamed['fort_name']
    assert other.fort_name == 'The last light keep'
    assert client.get('/api/hearthfront/me').json()['fort_name'] == renamed['fort_name']
    signed_in_again = Client()
    signed_in_again.force_login(player.user)
    assert signed_in_again.get('/api/hearthfront/me').json()['fort_name'] == renamed['fort_name']
    assert player.deck and player.cards.count() == 24


@pytest.mark.parametrize('name', ['A', 'x' * 40, ' Étoile '], ids=['minimum', 'maximum', 'trimmed-unicode'])
def test_valid_name_boundaries(client, name):
    response = update(client, {'fort_name': name})
    assert response.status_code == 200
    assert response.json()['fort_name'] == name.strip()


@pytest.mark.parametrize(
    'name',
    [
        None,
        True,
        4,
        [],
        {},
        '',
        '   ',
        'x' * 41,
        'Keep\nName',
        'Keep\tName',
        'Keep\x00Name',
        'Keep\x7fName',
        'Keep\x85Name',
        'Keep\u2028Name',
        'Keep\u2029Name',
        'Keep\u202eName',
        '\u200b',
        '\ud800',
    ],
    ids=[
        'null',
        'boolean',
        'integer',
        'array',
        'object',
        'empty',
        'spaces',
        'too-long',
        'newline',
        'tab',
        'nul',
        'delete',
        'next-line',
        'line-separator',
        'paragraph-separator',
        'bidi-control',
        'invisible',
        'surrogate',
    ],
)
def test_invalid_names_fail_without_changing_the_profile(client, player, name):
    response = update(client, {'fort_name': name})
    assert response.status_code == 400
    assert response.json()['error']
    player.refresh_from_db()
    assert player.fort_name == 'The last light keep'


@pytest.mark.parametrize(
    'payload',
    [
        {},
        {'username': 'replacement'},
        {'fort_name': 'Castle', 'is_staff': True},
        {'fort_name': 'Castle', 'player_id': 2},
    ],
)
def test_only_the_explicit_fort_name_field_is_writable(client, player, payload):
    assert update(client, payload).status_code == 400
    player.refresh_from_db()
    assert player.fort_name == 'The last light keep'
    assert player.user.username == 'keep-owner'
    assert player.user.is_staff is False


def test_rename_requires_authentication_and_csrf(player):
    assert update(Client(), {'fort_name': 'Anonymous Keep'}).status_code == 401
    client = Client(enforce_csrf_checks=True)
    client.force_login(player.user)
    assert update(client, {'fort_name': 'Forged Keep'}).status_code == 403
    csrf = client.get('/api/hearthfront/csrf').json()['csrfToken']
    response = update(client, {'fort_name': 'Protected Keep'}, HTTP_X_CSRFTOKEN=csrf)
    assert response.status_code == 200


def test_current_name_is_serialized_for_live_replayed_and_finished_matches(client, player):
    with patch('thenewboston.hearthfront.services.engine.heuristic_plan', return_value={}):
        started = services.start_match(player)
        assert started['fort_name'] == 'The last light keep'
        advanced = services.submit_plan(player, started['id'], {'round': 1})
    assert advanced['replay']
    original_state = deepcopy(Match.objects.get(pk=started['id']).state)
    assert update(client, {'fort_name': 'Moss & Moonlight'}).status_code == 200
    live = client.get(f'/api/hearthfront/matches/{started["id"]}').json()
    assert live['fort_name'] == 'Moss & Moonlight'
    assert live['replay'] == advanced['replay']
    assert Match.objects.get(pk=started['id']).state == original_state
    finished = services.concede_match(player, started['id'])
    assert finished['fort_name'] == 'Moss & Moonlight'
    assert update(client, {'fort_name': 'The Next Chapter'}).status_code == 200
    historical = client.get(f'/api/hearthfront/matches/{started["id"]}').json()
    assert historical['fort_name'] == 'The Next Chapter'
    assert historical['status'] == 'finished'
