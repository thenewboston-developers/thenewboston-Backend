"""Malformed public payloads must fail cleanly without changing game state."""

import json

import pytest
from django.core.cache import cache
from django.test import Client

from thenewboston.hearthfront import services
from thenewboston.hearthfront.models import Match
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db


@pytest.fixture
def authenticated():
    cache.clear()
    player = create_player('input-review', 'Fort!Input!8675309')
    client = Client(raise_request_exception=False)
    client.force_login(player.user)
    return client, player


@pytest.mark.parametrize(
    'method,path',
    [
        ('put', 'deck'),
        ('post', 'packs'),
        ('post', 'listings'),
        ('post', 'wallet/transfer'),
    ],
)
@pytest.mark.parametrize('payload', [None, [], True, 42, 'not an object'])
def test_nonobject_json_is_rejected_on_public_game_routes(authenticated, method, path, payload):
    client, player = authenticated
    response = getattr(client, method)(
        '/api/hearthfront/' + path,
        data=json.dumps(payload),
        content_type='application/json',
    )
    assert response.status_code == 400, (path, payload, response.status_code)
    assert response.json()['error']
    assert player.cards.count() == 24
    assert services.me(player)['account']['balance'] == 0


@pytest.mark.parametrize(
    'method,path,payload',
    [
        ('put', 'deck', {'card_ids': {}}),
        ('put', 'deck', {'card_ids': [None] * 24}),
        ('put', 'deck', {'card_ids': [{}] * 24}),
        ('put', 'deck', {'card_ids': [True] * 24}),
        ('post', 'listings', {'card_id': {}, 'price': 100}),
        ('post', 'listings', {'card_id': 'irrelevant', 'price': []}),
        ('post', 'wallet/transfer', {'recipient': {}, 'amount': 10}),
        ('post', 'wallet/transfer', {'recipient': [], 'amount': 10}),
        ('post', 'wallet/transfer', {'recipient': '0' * 64, 'amount': {}}),
        ('post', 'wallet/transfer', {'recipient': '0' * 64, 'amount': []}),
    ],
)
def test_malformed_fields_produce_client_errors(authenticated, method, path, payload):
    client, player = authenticated
    response = getattr(client, method)(
        '/api/hearthfront/' + path,
        data=json.dumps(payload),
        content_type='application/json',
    )
    assert 400 <= response.status_code < 500, (path, payload, response.status_code)
    assert player.cards.count() == 24
    assert services.me(player)['account']['balance'] == 0


@pytest.mark.parametrize(
    'payload',
    [
        {'placements': None},
        {'placements': {}},
        {'placements': [None]},
        {'placements': [{'card_id': [], 'lane': 0}]},
        {'placements': [{'card_id': {}, 'lane': 0}]},
        {'items': False},
        {'items': [True]},
        {'items': [{'card_id': [], 'target_id': {}}]},
        {'orders': None},
        {'orders': []},
        {'orders': {'unknown': []}},
        {'round': []},
        {'round': {}},
        {'round': None},
        {'round': True},
    ],
)
def test_malformed_plans_do_not_advance_the_round(authenticated, payload):
    client, player = authenticated
    match = services.start_match(player)
    response = client.post(
        f'/api/hearthfront/matches/{match["id"]}/plan',
        data=json.dumps({'round': 1, **payload}),
        content_type='application/json',
    )
    assert 400 <= response.status_code < 500, (payload, response.status_code)
    assert Match.objects.get(pk=match['id']).state['round'] == 1


@pytest.mark.parametrize(
    'body,status',
    [
        (b'\xff', 400),
        (b'{"password":"\xff"}', 400),
        (b'{"unknown":"' + b'x' * 64_000 + b'"}', 413),
        (b'{"unknown":' + b'[' * 12_000 + b'0' + b']' * 12_000 + b'}', 400),
        (b'{"unknown":' + b'9' * 5000 + b'}', 400),
    ],
    ids=['invalid-utf8', 'invalid-utf8-field', 'oversized', 'excessive-nesting', 'excessive-integer'],
)
def test_invalid_encoding_and_json_complexity_are_client_errors(authenticated, body, status):
    client, _ = authenticated
    response = client.post('/api/hearthfront/packs', data=body, content_type='application/json')
    assert response.status_code == status
