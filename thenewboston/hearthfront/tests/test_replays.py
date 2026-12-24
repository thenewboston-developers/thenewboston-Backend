"""Replay snapshots preserve combat causality without leaking hidden information."""

import json
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.utils import timezone

from thenewboston.hearthfront import catalog, engine, replays, services
from thenewboston.hearthfront.models import Match
from thenewboston.hearthfront.tests.helpers import create_player
from thenewboston.hearthfront.tests.test_engine import battle, card


@pytest.mark.parametrize(
    'kinds,expected',
    [
        ([], 2300),
        (['place', 'retreat'], 3700),
        (['item', 'rest', 'guard'], 3200),
        (['attack', 'attack'], 4500),
        (['ability'], 3200),
        (['fatigue'], 3900),
        (['fatigue', 'ability'], 4800),
        (['boss'], 3700),
        (['fatigue', 'boss'], 5300),
    ],
)
def test_replay_phase_duration(kinds, expected):
    assert replays.duration_ms([{'type': kind} for kind in kinds]) == expected


def test_deaths_share_a_lane_pause_and_full_round_allowance_is_bounded():
    deaths = [{'type': 'death', 'lane': lane} for lane in range(4) for _ in range(2)]
    events = [{'type': kind} for kind in ('reveal', 'place', 'item', 'ability', 'fatigue')]
    events += [{'type': 'attack', 'lane': lane} for lane in range(4) for _ in range(2)]
    assert replays.duration_ms(deaths[:2]) == 3300
    assert replays.duration_ms(events + deaths) == 19_900
    # A boss adds either one fort strike or one Grand Finale frame.
    surge = {'type': 'attack', 'lane': 0, 'source_type': 'fort'}
    assert replays.duration_ms(events + deaths + [surge]) == 21_000
    assert replays.duration_ms(events + deaths + [{'type': 'boss'}]) == replays.MAX_DURATION_MS == 21_300


def test_backend_allowances_match_the_shared_frontend_replay_timing_cases():
    fixture = Path(__file__).resolve().parent / 'fixtures/replay-timings.json'
    for example in json.loads(fixture.read_text()):
        events = [{'type': kind} for kind in example['types']]
        events += [{'type': 'attack'} for _ in range(example['attacks'])]
        events += [{'type': 'death', 'lane': lane} for lane in example['death_lanes']]
        assert replays.duration_ms(events) == example['duration_ms'], example['name']


@pytest.mark.django_db
def test_match_siege_start_round_exposes_the_authoritative_catalog_setting(monkeypatch):
    player = create_player('siege-metadata', 'Woodland!Lanterns!492')
    monkeypatch.setattr(catalog, 'FATIGUE_ROUND', 12)
    started = services.start_match(player)
    assert started['siege_start_round'] == 12
    assert services.get_match(player, started['id'])['siege_start_round'] == 12


@pytest.mark.django_db
def test_siege_replay_allowance_preserves_the_full_next_planning_window():
    player = create_player('siege-timing', 'Woodland!Lanterns!593')
    now = timezone.now()
    with patch('thenewboston.hearthfront.services.engine.heuristic_plan', return_value={}):
        with patch('thenewboston.hearthfront.services.timezone.now', return_value=now):
            started = services.start_match(player)
            match = Match.objects.get(pk=started['id'])
            match.state['round'] = catalog.FATIGUE_ROUND
            match.save(update_fields=['state'])
            result = services.submit_plan(player, match.id, {'round': catalog.FATIGUE_ROUND})
    assert result['replay']['duration_ms'] == 3900
    assert result['planning_starts_at'] == (now + timedelta(milliseconds=3900)).isoformat()
    assert (
        result['deadline'] == (now + timedelta(milliseconds=3900, seconds=services.rules()['plan_seconds'])).isoformat()
    )


def test_replay_reveals_played_enemy_cards_at_original_health_only():
    previous = battle()
    own = card('steve-the-goose', '-player')
    enemy = card('steve-the-goose', '-enemy')
    ward = card('ward', '-enemy')
    hidden = card('kevin', '-unplayed-enemy')
    deck_card = card('dennis-the-dragon', '-hidden-deck')
    previous['sides']['player']['lanes'][0] = own
    previous['sides']['opponent']['hand'] = [enemy, ward, hidden]
    previous['sides']['opponent']['deck'] = [deck_card]
    original = deepcopy(previous)
    resolved = engine.resolve_round(
        previous,
        {'orders': {own['id']: 'attack'}},
        {
            'placements': [{'card_id': enemy['id'], 'lane': 0}],
            'items': [{'card_id': ward['id'], 'target_id': enemy['id']}],
            'orders': {enemy['id']: 'attack'},
        },
    )
    replay = replays.build(previous, resolved)
    assert previous == original
    assert replay['before']['sides']['opponent']['lanes'] == [None] * 4
    assert 'hand' not in replay['before']['sides']['opponent']
    assert all('deck' not in board for board in replay['before']['sides'].values())
    assert replay['cards'][own['id']]['health'] == 1
    assert resolved['sides']['player']['fallen'][0]['health'] == 0
    assert replay['cards'][enemy['id']]['health'] == 1
    assert replay['cards'][ward['id']]['item_type'] == 'shield'
    assert hidden['id'] not in json.dumps(replay)
    assert deck_card['id'] not in json.dumps(replay)
    assert all(event['round'] == previous['round'] for event in replay['events'])
    assert not any(event['type'] == 'round' for event in replay['events'])
    assert replay['duration_ms'] == 7800


@pytest.mark.django_db
def test_replay_persists_once_and_never_enters_the_ai_perspective():
    player = create_player('replay-player', 'Replay!Hidden!4139')
    now = timezone.now()
    ai_views = []

    def ai_plan(state, side):
        ai_views.append(deepcopy(state))
        assert side == 'opponent'
        assert 'hand' not in state['sides']['player']
        assert '_replay' not in state and 'replay' not in state
        assert '_planning_starts_at' not in state
        return {}

    with patch('thenewboston.hearthfront.services.engine.heuristic_plan', side_effect=ai_plan):
        with patch('thenewboston.hearthfront.services.timezone.now', return_value=now) as clock:
            started = services.start_match(player)
            assert 'replay' not in started
            clock.return_value = now + timedelta(seconds=8)
            first = services.submit_plan(player, started['id'], {'round': 1})
            assert first['replay']['round'] == 1
            assert first['replay']['duration_ms'] == 2300
            assert first['planning_starts_at'] == (now + timedelta(seconds=10.3)).isoformat()
            assert first['deadline'] == (now + timedelta(seconds=190.3)).isoformat()
            assert services.get_match(player, started['id']) == first
            clock.return_value = now + timedelta(seconds=20)
            second = services.submit_plan(player, started['id'], {'round': 2})
    saved = Match.objects.get(pk=started['id'])
    assert second['replay']['round'] == 2
    assert saved.state['_replay'] == second['replay']
    assert '_replay' not in json.dumps(second)
    assert 'replay' not in json.dumps(second['replay']['before'])
    assert len(ai_views) == 3
    own_hand_ids = {value['id'] for value in saved.state['sides']['player']['hand']}
    assert all(value not in json.dumps(ai_views[-1]) for value in own_hand_ids)


@pytest.mark.django_db
def test_expiry_includes_replay_allowance_then_a_full_planning_window():
    player = create_player('replay-timer', 'Castle!Countdown!9403')
    now = timezone.now()
    with patch('thenewboston.hearthfront.services.engine.heuristic_plan', return_value={}):
        with patch('thenewboston.hearthfront.services.timezone.now', return_value=now) as clock:
            state = services.start_match(player)
            state = services.submit_plan(player, state['id'], {'round': 1})
            clock.return_value = now + timedelta(seconds=181)
            assert services.get_match(player, state['id'])['round'] == 2
            clock.return_value = now + timedelta(seconds=182.3)
            after_expiry = services.get_match(player, state['id'])
    assert after_expiry['round'] == 3
    assert after_expiry['replay']['round'] == 2
    assert after_expiry['planning_starts_at'] == (now + timedelta(seconds=184.6)).isoformat()
    assert after_expiry['deadline'] == (now + timedelta(seconds=364.6)).isoformat()


@pytest.mark.django_db
def test_finished_replay_keeps_pre_win_card_level_and_includes_result():
    player = create_player('replay-win', 'Replay!Victory!1043')
    with patch('thenewboston.hearthfront.services.engine.heuristic_plan', return_value={}):
        match = Match.objects.get(pk=services.start_match(player)['id'])
    gary = player.cards.filter(definition_id='gary-the-gnome').first()
    gary.xp = 2
    gary.save()
    state = battle()
    state['sides']['player']['lanes'][0] = services.card_json(gary)
    state['sides']['opponent']['fort'] = 2
    match.state = state
    match.save()
    result = services.submit_plan(player, match.id, {'round': 8, 'orders': {str(gary.id): 'attack'}})
    assert result['status'] == 'finished'
    assert result['winner'] == 'player'
    assert result['replay']['cards'][str(gary.id)]['level'] == 1
    assert result['replay']['cards'][str(gary.id)]['health'] == 3
    assert result['sides']['player']['lanes'][0]['level'] == 2
    assert result['replay']['events'][-1]['type'] == 'finish'
    assert result['replay']['duration_ms'] == 3400


@pytest.mark.django_db
def test_rufus_rename_updates_collection_and_legacy_match_display_without_migration():
    player = create_player('rufus-fan', 'Rufus!Display!4834')
    copies = [value for value in services.collection(player) if value['definition_id'] == 'big-doug-the-innkeeper']
    assert len(copies) == 2
    assert all(value['name'] == 'Rufus the Doofus' for value in copies)
    legacy = battle()
    old_card = card('big-doug-the-innkeeper')
    old_card['name'] = 'Big Doug the Innkeeper'
    legacy['sides']['player']['lanes'][1] = old_card
    legacy['log'].append(
        {
            'round': 8,
            'type': 'place',
            'card_name': 'Big Doug the Innkeeper',
            'message': 'Big Doug the Innkeeper enters lane 2.',
        }
    )
    legacy['_replay'] = {'cards': {old_card['id']: deepcopy(old_card)}, 'events': deepcopy(legacy['log'])}
    saved = Match.objects.create(player=player, state=legacy, deadline=timezone.now() + timedelta(seconds=60))
    result = services.match_json(saved)
    assert 'Big Doug the Innkeeper' not in json.dumps(result)
    assert result['sides']['player']['lanes'][1]['definition_id'] == 'big-doug-the-innkeeper'
    assert result['replay']['cards'][old_card['id']]['name'] == 'Rufus the Doofus'
    saved.refresh_from_db()
    assert saved.state['sides']['player']['lanes'][1]['name'] == 'Big Doug the Innkeeper'
    assert catalog.CARD_DEFINITIONS['big-doug-the-innkeeper']['name'] == 'Rufus the Doofus'
