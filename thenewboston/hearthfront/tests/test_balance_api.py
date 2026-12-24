"""Cross-player history access, stable exports, and honest card attribution."""

from copy import deepcopy
from datetime import timedelta
from uuid import UUID

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from thenewboston.hearthfront import balance, engine, services
from thenewboston.hearthfront.models import Match
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db
BASE = '/api/hearthfront/internal/'


@pytest.fixture
def owner():
    return create_player('history-owner', 'Protected!History!734')


@pytest.fixture
def staff():
    # Internal analysis staff need not also own a game account.
    user = get_user_model().objects.create_user('analyst', is_staff=True)
    client = Client()
    client.force_login(user)
    return client


def finished(owner, *, when=None, winner='player', snapshot=True, match_id=None):
    state = engine.new_match([services.card_json(card) for card in owner.cards.all()])
    if snapshot:
        state['_balance_snapshot'] = balance.snapshot_match(state)
    state.update(status='finished', winner=winner)
    state['log'] += [{'round': 1, 'type': 'finish', 'winner': winner, 'reason': 'fort_destroyed'}]
    fields = {'id': match_id} if match_id else {}
    return Match.objects.create(
        player=owner,
        state=state,
        status='finished',
        deadline=timezone.now(),
        finished_at=when or timezone.now(),
        **fields,
    )


def test_internal_history_requires_staff_even_for_own_battles(owner, staff):
    match = finished(owner)
    ordinary = Client()
    ordinary.force_login(owner.user)
    for path in ('battles', f'battles/{match.id}', 'card-balance'):
        assert Client().get(BASE + path).status_code == 401
        assert ordinary.get(BASE + path).status_code == 403
        response = staff.get(BASE + path)
        assert response.status_code == 200
        assert response.headers['Cache-Control'] == 'private, no-store'
        assert staff.post(BASE + path).status_code == 405
    assert staff.get(BASE + 'battles').json()['battles'][0]['username'] == 'history-owner'


def test_analysis_never_exposes_or_advances_live_matches(owner, staff):
    data = services.start_match(owner)
    active = Match.objects.get(id=data['id'])
    active.deadline = timezone.now() - timedelta(hours=1)
    active.ai_plan = {'do_not_publish': 'HIDDEN-AI-PLAN'}
    active.save()
    original = deepcopy(active.state)
    assert staff.get(BASE + 'battles').json()['battles'] == []
    assert staff.get(BASE + f'battles/{active.id}').status_code == 404
    assert staff.get(BASE + 'card-balance').json()['count'] == 0
    active.refresh_from_db()
    assert active.state == original and active.status == 'active'


def test_finished_export_is_complete_and_does_not_include_account_secrets(owner, staff):
    match = finished(owner)
    match.state['_private_debug'] = 'DO-NOT-EXPORT'
    match.ai_plan = {'private_debug': 'DO-NOT-EXPORT'}
    match.state['log'][0]['request_cookie'] = 'DO-NOT-EXPORT'
    match.state['sides']['player']['hand'][0]['signing_key'] = 'DO-NOT-EXPORT'
    match.save()
    response = staff.get(BASE + f'battles/{match.id}')
    result = response.json()
    assert 'DO-NOT-EXPORT' not in response.content.decode()
    assert owner.account_id not in response.content.decode()
    assert 'encrypted_signing_key' not in response.content.decode()
    assert result['history_quality'] == 'complete_start_snapshot'
    assert len(result['initial_snapshot']['sides']['opponent']['cards']) == 24
    assert result['initial_snapshot']['sides']['opponent']['draw_order_ids']
    assert result['events'][-1]['reason'] == 'fort_destroyed'


def test_cursor_handles_equal_timestamps_and_concurrent_new_results(owner, staff):
    when = timezone.now()
    matches = [finished(owner, when=when, match_id=UUID(int=index)) for index in (1, 2, 3)]
    first = staff.get(BASE + 'battles', {'limit': 2}).json()
    assert [item['id'] for item in first['battles']] == [str(matches[2].id), str(matches[1].id)]
    finished(owner, when=when + timedelta(minutes=1))
    second = staff.get(BASE + 'battles', {'limit': 2, 'cursor': first['next_cursor']}).json()
    assert [item['id'] for item in second['battles']] == [str(matches[0].id)]
    assert second['has_more'] is False and second['next_cursor'] is None


@pytest.mark.parametrize(
    'parameters',
    [
        {'limit': '0'},
        {'limit': '101'},
        {'limit': '1.5'},
        {'cursor': 'garbage'},
        {'since': 'yesterday'},
        {'since': '2026-09-22T10:00:00'},
        {'stage': '6'},
        {'winner': 'nobody'},
        {'chapter_id': 'unknown'},
        {'secret': 'anything'},
        {'since': '2026-09-23T00:00:00Z', 'until': '2026-09-22T00:00:00Z'},
    ],
)
def test_invalid_queries_fail_cleanly(staff, parameters):
    assert staff.get(BASE + 'battles', parameters).status_code == 400


def test_filters_and_invalid_ids(owner, staff):
    match = finished(owner)
    query = {
        'username': owner.user.username,
        'winner': 'player',
        'chapter_id': 'skirmish',
        'since': (match.finished_at - timedelta(seconds=1)).isoformat(),
        'until': (match.finished_at + timedelta(seconds=1)).isoformat(),
        'rules_fingerprint': match.state['_balance_snapshot']['rules_fingerprint'],
    }
    assert staff.get(BASE + 'battles', query).json()['count'] == 1
    assert staff.get(BASE + 'battles', {**query, 'winner': 'opponent'}).json()['count'] == 0
    assert staff.get(BASE + 'battles/------------------------------------').status_code == 400


def test_snapshot_freezes_starting_stats_and_is_not_returned_to_live_client(owner):
    result = services.start_match(owner)
    match = Match.objects.get(id=result['id'])
    snapshot = match.state['_balance_snapshot']
    initial = deepcopy(snapshot)
    source = match.state['sides']['player']['hand'][0]
    source['health'] = 0
    source['xp'] = 999
    assert snapshot == initial
    assert '_balance_snapshot' not in result
    assert 'draw_order_ids' not in str(result)
    assert len(snapshot['rules_fingerprint']) == 64


def test_card_metrics_separate_sides_levels_versions_and_cap_overkill(owner, staff):
    match = finished(owner)
    snapshot = match.state['_balance_snapshot']
    human = snapshot['sides']['player']['cards'][0]
    enemy = snapshot['sides']['opponent']['cards'][0]
    match.state['log'] = [
        {'type': 'place', 'card_id': human['id'], 'side': 'player'},
        {
            'type': 'attack',
            'card_id': human['id'],
            'side': 'player',
            'target_id': enemy['id'],
            'target_type': 'character',
            'amount': 12,
            'health_before': 2,
            'health_after': 0,
            'health_lost': 2,
            'guard_prevented': 3,
            'shield_absorbed': 1,
        },
        {
            'type': 'attack',
            'card_id': human['id'],
            'side': 'player',
            'target_type': 'fort',
            'amount': 12,
            'health_before': 3,
            'health_after': 0,
        },
        {'type': 'death', 'card_id': enemy['id'], 'side': 'opponent'},
    ]
    match.save()
    data = staff.get(BASE + 'card-balance').json()
    human_row = next(
        row for row in data['cards'] if row['definition_id'] == human['definition_id'] and row['side'] == 'player'
    )
    enemy_row = next(
        row for row in data['cards'] if row['definition_id'] == enemy['definition_id'] and row['side'] == 'opponent'
    )
    assert human_row['deck_battles'] == 1
    assert human_row['deployed_copies'] == 1
    assert human_row['played_battles'] == human_row['played_wins'] == 1
    assert human_row['character_damage'] == 2 and human_row['fort_damage'] == 3
    assert human_row['decisive_win_rate'] == 1.0
    assert enemy_row['damage_taken'] == 2 and enemy_row['guard_prevented'] == 3
    assert enemy_row['deaths'] == 1 and enemy_row['decisive_win_rate'] == 0.0
    older = deepcopy(match)
    older.state = deepcopy(match.state)
    older.state['_balance_snapshot']['rules_fingerprint'] = 'earlier-balance'
    separate = balance.card_metrics([match, older])
    assert len(separate) == 2 * len(data['cards'])


def test_legacy_history_is_available_without_inventing_starting_stats(owner, staff):
    match = finished(owner, snapshot=False)
    attacker = match.state['sides']['player']['hand'][0]
    match.state['log'].append({'type': 'attack', 'card_id': attacker['id'], 'amount': 100})
    match.save()
    detail = staff.get(BASE + f'battles/{match.id}').json()
    assert detail['initial_snapshot'] is None
    assert detail['history_quality'] == 'legacy_final_state_only'
    data = staff.get(BASE + 'card-balance').json()
    assert data['legacy_battles'] == 1
    assert all(row['starting_level'] is None for row in data['cards'])
    assert data['cards']
    row = next(
        row for row in data['cards'] if row['definition_id'] == attacker['definition_id'] and row['side'] == 'player'
    )
    assert row['damage_events_without_hp_detail'] == 1
    assert row['character_damage'] == row['fort_damage'] == 0
