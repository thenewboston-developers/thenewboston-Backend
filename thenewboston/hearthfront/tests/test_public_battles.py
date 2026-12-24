"""Completed battles are reviewable by everyone without expanding live access."""

import json
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.test import Client
from django.utils import timezone

from thenewboston.hearthfront import engine
from thenewboston.hearthfront.models import Match
from thenewboston.hearthfront.tests.test_engine import battle, card
from thenewboston.hearthfront.tests.test_profiles import player

pytestmark = pytest.mark.django_db


@pytest.fixture
def completed_battle():
    owner = player('BattleHistorian', 1, 91)
    state = battle()
    attacker = card('gary-the-gnome', '-public')
    defender = card('steve-the-goose', '-public')
    state['sides']['player']['lanes'][0] = attacker
    state['sides']['opponent']['lanes'][0] = defender
    state = engine.resolve_round(state, {'orders': {attacker['id']: 'attack'}}, {})
    state = engine.concede(state, 'opponent')
    return Match.objects.create(
        player=owner,
        state=state,
        status='finished',
        finished_at=timezone.now(),
        deadline=timezone.now() - timedelta(minutes=3),
    )


@pytest.mark.parametrize('viewer', ['anonymous', 'owner', 'other'])
def test_completed_battle_is_readable_from_any_player_perspective(completed_battle, viewer):
    client = Client()
    if viewer == 'owner':
        client.force_login(completed_battle.player.user)
    elif viewer == 'other':
        client.force_login(player('BattleSpectator', 2).user)
    response = client.get(f'/api/hearthfront/battles/{completed_battle.id}')
    assert response.status_code == 200, response.content
    result = response.json()
    assert result['id'] == str(completed_battle.id)
    assert result['read_only'] is True
    assert result['status'] == 'finished'
    assert result['winner'] == 'player'
    assert result['player'] == {
        'username': 'BattleHistorian',
        'fort_name': completed_battle.player.fort_name,
        'avatar_url': None,
        'fort_image_url': None,
    }
    assert result['opponent_name'] == 'The woodland outpost'
    assert result['finished_at'] == completed_battle.finished_at.isoformat()
    assert result['log'] == completed_battle.state['log']
    assert any(event['type'] == 'attack' for event in result['log'])
    assert result['log'][-1]['type'] == 'finish'
    assert result['sides']['player']['lanes'][0]['name'] == 'Gary the Gnome'
    assert result['sides']['opponent']['fallen'][0]['name'] == 'Steve the Goose'


def test_public_battle_excludes_hidden_state_and_never_changes_saved_data(completed_battle):
    match = completed_battle
    match.ai_plan = {'secret': 'PRIVATE-AI-PLAN'}
    match.draft_plan = {'secret': 'PRIVATE-DRAFT'}
    match.card_ids = ['PRIVATE-ORIGINAL-DECK']
    match.state.update(
        _balance_snapshot={'secret': 'PRIVATE-ORIGINAL-SNAPSHOT'},
        _replay={'before': {'hand': ['PRIVATE-REPLAY-HAND']}},
        _crest_earned='PRIVATE-CREST',
        _planning_starts_at='PRIVATE-PLANNING-TIME',
        unknown_private_field='PRIVATE-STATE-FIELD',
    )
    for side, board in match.state['sides'].items():
        board['hand'] = [card('kevin', f'-PRIVATE-{side}-HAND')]
        board['deck'] = [card('dennis-the-dragon', f'-PRIVATE-{side}-DECK')]
        board['remaining_deck'] = [card('dennis-the-dragon', f'-PRIVATE-{side}-REMAINING-DECK')]
        board['private_notes'] = 'PRIVATE-BOARD-FIELD'
    match.state['sides']['player']['lanes'][0]['private_notes'] = 'PRIVATE-CARD-FIELD'
    match.state['log'][0]['private_notes'] = 'PRIVATE-EVENT-FIELD'
    match.save()
    original = deepcopy(match.state)
    with (
        patch('thenewboston.hearthfront.services.expire_if_needed') as expire,
        patch('thenewboston.hearthfront.services.apply_match_updates') as update,
    ):
        response = Client().get(f'/api/hearthfront/battles/{match.id}')
    assert response.status_code == 200
    expire.assert_not_called()
    update.assert_not_called()
    result = response.json()
    assert 'PRIVATE' not in json.dumps(result)
    assert not {'replay', 'draft_plan', 'ai_plan', 'card_ids', 'account', 'balance', 'campaign_progress'} & set(result)
    assert not {'account_number', 'balance', 'encrypted_signing_key', 'deck'} & set(result['player'])
    for side in result['sides'].values():
        assert set(side) == {'fort', 'lanes', 'bench', 'fallen', 'spent', 'hand_count', 'deck_count'}
        assert side['hand_count'] == side['deck_count'] == 1
    match.refresh_from_db()
    assert match.state == original
    assert match.ai_plan == {'secret': 'PRIVATE-AI-PLAN'}
    assert match.draft_plan == {'secret': 'PRIVATE-DRAFT'}
    match.player.refresh_from_db()
    assert match.player.deck == ['PRIVATE-DECK']
    assert match.player.account.balance == 91


def test_public_chapter_battle_has_stage_context_without_current_campaign_progress(completed_battle):
    completed_battle.chapter_id = 'oddwick'
    completed_battle.stage_number = 2
    completed_battle.save(update_fields=['chapter_id', 'stage_number'])
    result = Client().get(f'/api/hearthfront/battles/{completed_battle.id}').json()
    assert result['chapter_id'] == result['edition_id'] == 'oddwick'
    assert result['chapter_name'] == 'The Oddwick Parade'
    assert result['stage_number'] == 2
    assert result['stage_name'] == 'The Snack Counter'
    assert result['opponent_name'] == 'The Midnight Diner'
    assert 'campaign_progress' not in result


def test_active_battles_stay_private_even_after_deadline_and_other_private_routes_stay_locked(completed_battle):
    owner = completed_battle.player
    active = Match.objects.create(player=owner, state=battle(), deadline=timezone.now() - timedelta(minutes=3))
    anonymous = Client()
    spectator = Client()
    spectator.force_login(player('PrivateSpectator', 2).user)
    own = Client()
    own.force_login(owner.user)
    for client in (anonymous, spectator, own):
        assert client.get(f'/api/hearthfront/battles/{active.id}').status_code == 404
    for match in (active, completed_battle):
        assert anonymous.get(f'/api/hearthfront/matches/{match.id}').status_code == 401
        assert spectator.get(f'/api/hearthfront/matches/{match.id}').status_code == 404
        for action in ('plan', 'draft', 'concede'):
            assert (
                spectator.post(
                    f'/api/hearthfront/matches/{match.id}/{action}', {}, content_type='application/json'
                ).status_code
                == 404
            )
    active.refresh_from_db()
    assert active.state['round'] == 8
    assert active.status == 'active'


@pytest.mark.parametrize('method', ['post', 'put', 'patch', 'delete'])
def test_public_battle_only_accepts_get(completed_battle, method):
    response = getattr(Client(), method)(f'/api/hearthfront/battles/{completed_battle.id}')
    assert response.status_code == 405
    assert set(response.headers['Allow'].split(', ')) == {'GET', 'OPTIONS'}


def test_invalid_and_missing_battles_return_json_errors():
    client = Client()
    invalid = client.get('/api/hearthfront/battles/not-a-match-id')
    assert invalid.status_code == 400 and invalid.json()['error']
    missing = client.get(f'/api/hearthfront/battles/{uuid4()}')
    assert missing.status_code == 404
    assert missing.json()['error'] == 'Completed battle not found.'
