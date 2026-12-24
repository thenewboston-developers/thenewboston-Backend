"""Only a live battle's owner can inspect an unordered list of their draw pile."""

import json
import random
from copy import deepcopy
from unittest.mock import patch

import pytest
from django.test import Client

from thenewboston.hearthfront import engine, replays
from thenewboston.hearthfront.models import Match
from thenewboston.hearthfront.tests.helpers import create_player
from thenewboston.hearthfront.tests.test_engine import deck


@pytest.mark.parametrize('side', engine.SIDES)
def test_remaining_deck_is_opt_in_own_only_and_independent_of_draw_order(side):
    state = engine.new_match(deck(), rng=random.Random(3))
    original = deepcopy(state)
    other = engine._other(side)
    default = engine.public_state(state, side)
    assert all('remaining_deck' not in board for board in default['sides'].values())

    public = engine.public_state(state, side, include_remaining_deck=True)
    remaining = public['sides'][side]['remaining_deck']
    expected = sorted(
        state['sides'][side]['deck'],
        key=lambda card: (card['play_cost'], card['name'].casefold(), card.get('level', 1), card['id']),
    )
    assert [card['id'] for card in remaining] == [card['id'] for card in expected]
    assert len(remaining) == public['sides'][side]['deck_count'] == 20
    assert 'remaining_deck' not in public['sides'][other]
    assert 'hand' not in public['sides'][other]
    assert all('deck' not in board for board in public['sides'].values())
    for hidden in state['sides'][other]['deck'] + state['sides'][other]['hand']:
        assert hidden['id'] not in json.dumps(public)

    reversed_state = deepcopy(state)
    reversed_state['sides'][side]['deck'].reverse()
    assert engine.public_state(reversed_state, side, include_remaining_deck=True) == public
    remaining[0]['health'] = -99
    remaining.clear()
    assert state == original


def test_empty_pile_is_available_but_finished_matches_and_replays_keep_piles_hidden():
    state = engine.new_match(deck(), rng=random.Random(3))
    resolved = engine.resolve_round(state, {}, {})
    replay = replays.build(state, resolved)
    assert 'remaining_deck' not in json.dumps(replay)
    for side in engine.SIDES:
        for hidden in state['sides'][side]['deck']:
            assert hidden['id'] not in json.dumps(replay)

    state['sides']['player']['deck'] = []
    assert engine.public_state(state, include_remaining_deck=True)['sides']['player']['remaining_deck'] == []
    finished = engine.concede(state)
    assert all(
        'remaining_deck' not in board
        for board in engine.public_state(finished, include_remaining_deck=True)['sides'].values()
    )


@pytest.mark.django_db
def test_live_owner_api_shows_updated_pile_without_expanding_access_or_replays():
    player = create_player('pile-owner', 'Plan!Forest!Forts!93')
    other = create_player('pile-spectator', 'Plan!Forest!Forts!94')
    owner_client, spectator_client = Client(), Client()
    owner_client.force_login(player.user)
    spectator_client.force_login(other.user)
    with patch('thenewboston.hearthfront.services.engine.heuristic_plan', return_value={}):
        start = owner_client.post('/api/hearthfront/matches', {}, content_type='application/json')
        assert start.status_code == 200
        started = start.json()
        own_pile = started['sides']['player']['remaining_deck']
        assert len(own_pile) == 20
        assert 'remaining_deck' not in started['sides']['opponent']
        path = f'/api/hearthfront/matches/{started["id"]}'
        assert Client().get(path).status_code == 401
        assert spectator_client.get(path).status_code == 404
        stored = Match.objects.get(pk=started['id'])
        drawn_id = stored.state['sides']['player']['deck'][0]['id']
        response = owner_client.post(f'{path}/plan', {'round': 1}, content_type='application/json')
    assert response.status_code == 200
    result = response.json()
    remaining_ids = {card['id'] for card in result['sides']['player']['remaining_deck']}
    assert len(remaining_ids) == result['sides']['player']['deck_count'] == 19
    assert remaining_ids == {card['id'] for card in own_pile} - {drawn_id}
    assert 'remaining_deck' not in json.dumps(result['replay'])

    response = owner_client.post(f'{path}/concede', {}, content_type='application/json')
    assert response.status_code == 200
    assert 'remaining_deck' not in json.dumps(response.json())
    review = Client().get(f'/api/hearthfront/battles/{started["id"]}')
    assert review.status_code == 200
    assert 'remaining_deck' not in json.dumps(review.json())
    for hidden_id in remaining_ids:
        assert hidden_id not in json.dumps(review.json())
