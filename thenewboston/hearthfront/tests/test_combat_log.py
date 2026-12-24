from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from thenewboston.hearthfront import catalog, engine, services
from thenewboston.hearthfront.tests.helpers import create_player
from thenewboston.hearthfront.tests.test_engine import battle, card


def events(state, kind):
    return [event for event in state['log'] if event['type'] == kind]


def test_same_named_enemies_have_distinct_combat_attribution_and_capped_health_loss():
    state = battle()
    player, enemy = card('steve-the-goose', '-player'), card('steve-the-goose', '-enemy')
    state['sides']['player']['lanes'][2] = player
    state['sides']['opponent']['lanes'][2] = enemy
    result = engine.resolve_round(state, {'orders': {player['id']: 'attack'}}, {'orders': {enemy['id']: 'attack'}})
    attacks = events(result, 'attack')
    assert len(attacks) == 2
    for event, source, target, side, target_side in (
        (attacks[0], player, enemy, 'player', 'opponent'),
        (attacks[1], enemy, player, 'opponent', 'player'),
    ):
        assert event['side'] == side
        assert event['target_side'] == target_side
        assert event['card_id'] == source['id']
        assert event['target_id'] == target['id']
        assert event['card_name'] == event['target_name'] == 'Steve the Goose'
        assert event['lane'] == 2
        assert event['target_type'] == 'character'
        assert (event['amount'], event['health_lost']) == (3, 1)
        assert (event['health_before'], event['health_after']) == (1, 0)
    assert {(event['side'], event['lane'], event['health_after']) for event in events(result, 'death')} == {
        ('player', 2, 0),
        ('opponent', 2, 0),
    }
    assert result['sides']['player']['fort'] == result['sides']['opponent']['fort'] == 25


@pytest.mark.parametrize(
    'attacker_id,defender_id,expected',
    [
        ('dennis-the-dragon', 'bruce-the-bear', (8, 1, 4, 3, 1, 6, 5)),
        ('gary-the-gnome', 'gary-the-gnome', (2, 0, 1, 1, 0, 3, 3)),
    ],
)
def test_log_explains_element_then_guard_then_actual_ward_absorption(attacker_id, defender_id, expected):
    state = battle()
    attacker, defender, ward = card(attacker_id, '-enemy'), card(defender_id, '-own'), card('ward')
    state['sides']['player']['lanes'][1] = defender
    state['sides']['player']['hand'] = [ward]
    state['sides']['opponent']['lanes'][1] = attacker
    result = engine.resolve_round(
        state,
        {'items': [{'card_id': ward['id'], 'target_id': defender['id']}], 'orders': {defender['id']: 'guard'}},
        {'orders': {attacker['id']: 'attack'}},
    )
    attack = events(result, 'attack')[0]
    assert (
        tuple(
            attack[key]
            for key in (
                'raw_damage',
                'element_bonus',
                'guard_prevented',
                'shield_absorbed',
                'amount',
                'health_before',
                'health_after',
            )
        )
        == expected
    )
    assert attack['guarded'] is True
    assert attack['card_element'] == attacker['element']
    assert attack['target_element'] == defender['element']
    assert attack['raw_damage'] - attack['guard_prevented'] - attack['shield_absorbed'] == attack['amount']
    guard = events(result, 'guard')[0]
    assert (guard['side'], guard['card_id'], guard['card_name'], guard['lane']) == (
        'player',
        defender['id'],
        defender['name'],
        1,
    )


def test_healing_and_rest_log_health_at_each_phase_before_combat():
    state = battle()
    dale, potion, enemy = card('old-man-dale-the-druid', health=1), card('healing-potion'), card('gary-the-gnome')
    state['sides']['player']['lanes'][3] = dale
    state['sides']['player']['hand'] = [potion]
    state['sides']['opponent']['lanes'][3] = enemy
    result = engine.resolve_round(
        state, {'items': [{'card_id': potion['id'], 'target_id': dale['id']}]}, {'orders': {enemy['id']: 'attack'}}
    )
    healing, resting, attack = events(result, 'item')[0], events(result, 'rest')[0], events(result, 'attack')[0]
    assert (healing['amount'], healing['health_before'], healing['health_after']) == (3, 1, 4)
    assert (healing['card_name'], healing['target_name'], healing['target_side'], healing['lane']) == (
        'Healing Potion',
        dale['name'],
        'player',
        3,
    )
    assert (resting['amount'], resting['health_before'], resting['health_after']) == (2, 4, 6)
    assert (attack['amount'], attack['health_before'], attack['health_after']) == (2, 6, 4)


def test_fort_attack_and_siege_record_actual_health_loss_by_side():
    state = battle(10)
    gary = card('gary-the-gnome')
    state['sides']['player']['lanes'][0] = gary
    state['sides']['opponent']['fort'] = 3
    result = engine.resolve_round(state, {'orders': {gary['id']: 'attack'}}, {})
    attack, siege = events(result, 'attack')[0], events(result, 'fatigue')[0]
    assert (attack['target_side'], attack['target_type'], attack['target_name']) == ('opponent', 'fort', 'Fort')
    assert attack['target_id'] is None
    assert attack['card_element'] == 'nature'
    assert attack['target_element'] is None and attack['element_bonus'] == 0
    assert (attack['health_before'], attack['health_after'], attack['health_lost']) == (3, 1, 2)
    assert siege['health_lost_by_side'] == {'player': 1, 'opponent': 1}
    assert siege['targets'][1]['health_after'] == 0
    assert result['winner'] == 'player'


@pytest.mark.parametrize(
    'attacker_id,defender_id,source_element,target_element',
    [
        ('steve-the-goose', 'frank-the-dwarf', 'water', 'fire'),
        ('frank-the-dwarf', 'gary-the-gnome', 'fire', 'nature'),
        ('gary-the-gnome', 'priya-the-storm-shaman', 'nature', 'lightning'),
        ('priya-the-storm-shaman', 'steve-the-goose', 'lightning', 'water'),
    ],
)
def test_element_pair_is_logged_even_when_guard_and_ward_block_all_damage(
    attacker_id, defender_id, source_element, target_element
):
    state = battle()
    attacker, defender, ward = card(attacker_id), card(defender_id), card('ward')
    state['sides']['player']['lanes'][0] = attacker
    state['sides']['opponent']['lanes'][0] = defender
    state['sides']['opponent']['hand'] = [ward]
    resolved = engine.resolve_round(
        state,
        {'orders': {attacker['id']: 'attack'}},
        {'orders': {defender['id']: 'guard'}, 'items': [{'card_id': ward['id'], 'target_id': defender['id']}]},
    )
    attack = events(resolved, 'attack')[0]
    assert (attack['card_element'], attack['target_element']) == (source_element, target_element)
    assert attack['element_bonus'] == 1
    assert attack['raw_damage'] == attacker['attack'] + 1
    assert attack['amount'] == attack['health_lost'] == 0
    assert attack['raw_damage'] == attack['guard_prevented'] + attack['shield_absorbed']
    assert attack['health_before'] == attack['health_after'] == defender['health']


@pytest.mark.django_db
def test_server_gives_new_matches_and_rounds_three_minute_deadlines():
    assert catalog.PLAN_SECONDS == services.rules()['plan_seconds'] == 180
    player = create_player('round-timer', 'Fort!Timer!4938')
    now = timezone.now()
    with patch('thenewboston.hearthfront.services.timezone.now', return_value=now) as clock:
        state = services.start_match(player)
        assert state['plan_seconds'] == 180
        assert state['planning_starts_at'] == now.isoformat()
        assert state['deadline'] == (now + timedelta(seconds=180)).isoformat()
        clock.return_value = now + timedelta(seconds=8)
        advanced = services.submit_plan(player, state['id'], {'round': state['round']})
        assert advanced['plan_seconds'] == 180
        replay_duration = timedelta(milliseconds=advanced['replay']['duration_ms'])
        assert advanced['planning_starts_at'] == (now + timedelta(seconds=8) + replay_duration).isoformat()
        assert advanced['deadline'] == (now + timedelta(seconds=188) + replay_duration).isoformat()
        assert services.get_match(player, state['id'])['deadline'] == advanced['deadline']
