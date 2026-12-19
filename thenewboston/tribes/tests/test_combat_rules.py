"""Health conservation and recovery prices, independent of action plumbing."""

from copy import deepcopy

from thenewboston.tribes import combat, services
from thenewboston.tribes.rules import RECIPES


def placed(item, *, entity_id=1, health=None, level=1, status='ready', **extra):
    entity = {'id': entity_id, 'item': item, 'level': level, 'status': status, **extra}
    if health is not None:
        entity['health'] = health
    return entity


def test_standings_count_only_landed_results_and_share_ranks_for_countries_level_in_everything():
    state = {
        'tribes': [{'id': i, 'name': f'Country {i}', 'produced': 0} for i in (3, 2, 1)],
        'attacks': [
            {
                'status': 'landed',
                'attacker_id': i,
                'target_tribe_id': 3,
                'result': {'sent': 15, 'stopped': 5, 'landed': 10},
            }
            for i in (2, 1)
        ],
    }
    state['attacks'].append({'status': 'in_flight', 'attacker_id': 3, 'target_tribe_id': 1})
    rows = combat.standings(state)
    assert [(row['tribe_id'], row['rank'], row['score']) for row in rows] == [(1, 1, 10), (2, 1, 10), (3, 3, -20)]
    assert [row['decided_by'] for row in rows] == ['tied', 'tied', None]
    assert sum(row['outgoing'] for row in rows) == sum(row['incoming'] for row in rows) == 20


def test_countries_level_on_score_are_placed_by_new_plots_and_then_by_goods_produced():
    def country(tribe_id, new_plots, produced):
        return {'id': tribe_id, 'name': f'Country {tribe_id}', 'new_plots': new_plots, 'produced': produced}

    state = {
        'tribes': [
            # Did nothing all tournament
            country(1, 0, 0),
            # Settled the most plots among those on zero points
            country(2, 3, 10),
            # Settled as many plots as the next country and produced more
            country(3, 1, 500),
            country(4, 1, 40),
            # Level with the first country in everything, so they share the last place
            country(5, 0, 0),
            # Took damage: no land or goods make up for a lower score
            country(6, 9, 9000),
            country(7, 0, 0),
        ],
        'attacks': [
            {
                'status': 'landed',
                'attacker_id': 7,
                'target_tribe_id': 6,
                'result': {'sent': 8, 'stopped': 0, 'landed': 8},
            }
        ],
    }
    rows = combat.standings(state)
    assert [(row['tribe_id'], row['rank'], row['decided_by']) for row in rows] == [
        (7, 1, None),
        (2, 2, 'new_plots'),
        (3, 3, 'production'),
        (4, 4, 'production'),
        (1, 5, 'tied'),
        (5, 5, 'tied'),
        (6, 7, None),
    ]
    assert [(row['new_plots'], row['production']) for row in rows[1:4]] == [(3, 10), (1, 500), (1, 40)]


def test_two_new_plots_beat_a_larger_starting_country_even_with_more_goods():
    state = {
        'tribes': [
            {'id': 1, 'name': 'United States', 'territory': 43, 'produced': 500},
            {'id': 2, 'name': 'Palestine', 'territory': 3, 'produced': 0},
        ],
        'jobs': [
            {'kind': 'settle', 'status': 'completed', 'tribe_id': 2, 'plot_id': 45},
            {'kind': 'settle', 'status': 'completed', 'tribe_id': 2, 'plot_id': 46},
            {'kind': 'settle', 'status': 'cancelled', 'tribe_id': 1, 'plot_id': 47},
            {'kind': 'settle', 'status': 'queued', 'tribe_id': 1, 'plot_id': 48},
            {'kind': 'settle', 'status': 'working', 'tribe_id': 1, 'plot_id': 49},
            {'kind': 'build', 'status': 'completed', 'tribe_id': 1, 'plot_id': 1},
        ],
    }
    services.initialize_new_plots(state['tribes'], state['jobs'])
    assert [(row['name'], row['new_plots'], row['rank']) for row in combat.standings(state)] == [
        ('Palestine', 2, 1),
        ('United States', 0, 2),
    ]


def test_forecast_uses_weakest_health_first_and_never_spills_to_another_target():
    target = placed('lumber_camp', health=150, level=3)
    defenses = [placed('stone_wall', entity_id=5), placed('barricade', entity_id=2)]
    original = deepcopy(defenses)
    result = combat.forecast(280, target, defenses)
    assert result['sent'] == 280
    assert (result['stopped'], result['landed'], result['wasted']) == (130, 150, 0)
    assert [hit['id'] for hit in result['defenses']] == [2, 5]
    assert result['target_remaining'] == 0
    assert defenses == original
    assert combat.forecast(500, target, defenses)['wasted'] == 220


def test_damaged_defense_uses_remaining_health_and_construction_stops_nothing():
    target = placed('catapult', health=0)
    defenses = [
        placed('fortress', entity_id=8, health=10),
        placed('barricade', entity_id=2),
        placed('stone_wall', entity_id=3, status='constructing'),
    ]
    result = combat.forecast(20, target, defenses)
    assert [hit['id'] for hit in result['defenses']] == [8, 2]
    assert [hit['damage'] for hit in result['defenses']] == [10, 10]
    assert (result['landed'], result['wasted'], result['score']) == (0, 0, 0)
    result = combat.forecast(50, target, defenses)
    assert (result['stopped'], result['landed'], result['wasted']) == (40, 0, 10)


def test_every_health_point_is_conserved_for_varied_hits():
    for target_health in range(0, 81, 8):
        for defense_health in range(0, 31, 3):
            for sent in range(0, 151, 7):
                result = combat.forecast(
                    sent,
                    placed('catapult', health=target_health),
                    [placed('barricade', entity_id=2, health=defense_health)],
                )
                assert sum(result[k] for k in ('stopped', 'landed', 'wasted')) == sent
                assert 0 <= result['landed'] <= target_health
                assert 0 <= result['stopped'] <= defense_health
                assert result['score'] == result['landed']


def test_health_scope_and_legacy_normalization_do_not_heal_recorded_damage():
    for item in (
        'house',
        'furnace',
        'workshop',
        'warehouse',
        'food_store',
        'treasury',
        'shipping_depot',
        'marketplace',
    ):
        entity = placed(item)
        assert combat.maximum_health(entity) is None
        assert not combat.targetable(entity)
    # A country's capital stands or falls with its town hall, the one town building that can be attacked
    hall = placed('town_hall')
    assert combat.maximum_health(hall) == 1000
    assert combat.health(hall) == 1000 and combat.targetable(hall)
    combat.normalize(hall)
    assert hall['health'] == 1000
    hall['health'] = 250
    combat.normalize(hall)
    assert hall['health'] == 250 and combat.targetable(hall)
    # It is never repaired, whatever health it has left
    assert combat.recovery(hall, 'repair') is None and combat.recovery(hall, 'rearm') is None
    hall['health'] = 0
    assert not combat.targetable(hall) and combat.recovery(hall, 'repair') is None
    for item, expected in [('catapult', 80), ('barricade', 30), ('lumber_camp', 50)]:
        entity = placed(item, target_id=3)
        combat.normalize(entity)
        assert entity['health'] == expected
        assert 'target_id' not in entity
        entity['health'] = 0
        combat.normalize(entity)
        assert entity['health'] == 0
        assert not combat.targetable(entity)
    assert combat.maximum_health(placed('lumber_camp', level=5)) == 250
    assert combat.maximum_health(placed('catapult', status='constructing')) is None


def test_repair_and_ammunition_costs_round_goods_up_and_use_latest_upgrade():
    assert combat.recovery(placed('stone_wall', health=0), 'repair') == {
        'inputs': {'stone_block': 5},
        'seconds': 3600,
    }
    assert combat.recovery(placed('lumber_camp', health=0, level=3), 'repair') == {
        'inputs': {'timber': 20, 'stone': 20},
        'seconds': 3600,
    }
    assert combat.recovery(placed('lumber_camp', health=149, level=3), 'repair') == {
        'inputs': {'timber': 1, 'stone': 1},
        'seconds': 24,
    }
    assert combat.recovery(placed('battering_ram', armed=False), 'rearm') == {
        'inputs': {'lumber': 3, 'iron_ingot': 1},
        'seconds': 300,
    }
    assert combat.recovery(placed('catapult', health=40), 'repair', facility_level=2) == {
        'inputs': {'lumber': 5, 'iron_ingot': 3},
        'seconds': 900,
    }
    assert combat.recovery(placed('catapult', armed=True), 'rearm') is None
    assert combat.recovery(placed('catapult'), 'repair') is None
    assert combat.recovery(placed('catapult', health=0, recovery_job_id=8), 'repair') is None
    assert [RECIPES[item]['seconds'] for item in ('barricade', 'stone_wall', 'fortress')] == [2400, 7200, 28800]


def test_integral_partial_repair_times_do_not_round_up_from_float_noise():
    for health, seconds in [(22, 1008), (43, 252)]:
        quote = combat.recovery(placed('lumber_camp', health=health), 'repair')
        assert quote['seconds'] == seconds
