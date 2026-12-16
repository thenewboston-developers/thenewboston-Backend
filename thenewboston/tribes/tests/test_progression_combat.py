"""Category counters, shared health, fire and nuclear collateral all use the landing resolver."""

from copy import deepcopy

from thenewboston.tribes import combat
from thenewboston.tribes.rules import UNITS


def entity(item, number, **extra):
    return {'id': number, 'item': item, 'status': 'ready', 'level': 1, **extra}


def forecast(item, defenses, targets=None):
    targets = targets or [entity('nuclear_missile', 100)]
    weapon = {'id': 1, 'item': item, 'damage': UNITS[item]['damage']}
    return combat.forecast(weapon['damage'], targets[0], [*defenses, *targets], weapons=[weapon])


def test_categories_only_hit_the_defenses_that_stop_them():
    wall = entity('stone_wall', 2)
    fort = entity('fortress', 3)
    assert forecast('battering_ram', [wall])['stopped'] == 8
    assert forecast('catapult', [wall])['stopped'] == 0
    assert forecast('catapult', [fort])['stopped'] == 80
    assert forecast('biplane_bomber', [wall, fort])['stopped'] == 0
    assert forecast('biplane_bomber', [entity('anti_aircraft_gun', 4)])['stopped'] == 600
    assert forecast('cruise_missile', [entity('sam_site', 5)])['stopped'] == 0
    assert forecast('cruise_missile', [entity('missile_defense', 6)])['stopped'] == 2500


def test_fire_passes_wood_untouched_but_hits_stone():
    defenses = [entity('barricade', 2), entity('palisade', 3), entity('stone_wall', 4)]
    result = forecast('fire_thrower', defenses)
    assert [(hit['id'], hit['damage']) for hit in result['defenses']] == [(4, 100)]
    assert result['landed'] == 20


def test_mixed_volley_shares_health_and_ignores_request_order():
    target = entity('nuclear_missile', 100)
    defenses = [entity('fortress', 2, health=10), target]
    weapons = [{'id': 10, 'item': 'battering_ram', 'damage': 8}, {'id': 11, 'item': 'catapult', 'damage': 80}]
    original = deepcopy(defenses)
    result = combat.forecast(88, target, defenses, weapons=weapons)
    assert result == combat.forecast(88, target, defenses, weapons=list(reversed(weapons)))
    assert result['stopped'] == 10
    assert result['landed'] == 78
    assert result['defenses'][0]['remaining'] == 0
    assert defenses == original


def test_nuclear_hits_category_defenses_then_shelter_then_all_production_and_weapons():
    targets = [entity('nuclear_missile', 100), entity('lumber_camp', 101, level=5), entity('house', 102)]
    defenses = [entity('missile_shield', 2), entity('fallout_shelter', 3), entity('stone_wall', 4)]
    result = forecast('nuclear_missile', defenses, targets)
    assert result['nuclear']
    assert [(hit['id'], hit['damage']) for hit in result['defenses']] == [(2, 6000), (3, 3000)]
    assert [(hit['id'], hit['damage']) for hit in result['targets']] == [(100, 1000), (101, 250)]
    assert result['landed'] == result['score'] == 1250
    assert result['target_remaining'] == 9000
    assert forecast('atomic_bomber', [entity('anti_aircraft_gun', 2), entity('fallout_shelter', 3)])['stopped'] == 3800
    assert forecast('cruise_missile', [entity('fallout_shelter', 3)])['stopped'] == 0


def test_destroyed_or_unfinished_defenses_and_targets_take_no_extra_damage():
    result = forecast(
        'nuclear_missile',
        [entity('missile_shield', 2, health=0), entity('fallout_shelter', 3, status='constructing')],
        [entity('lumber_camp', 100, health=0), entity('catapult', 101, status='constructing')],
    )
    assert result['landed'] == 0
    assert result['defenses'] == result['targets'] == []


def test_category_order_precedes_weapon_id_for_shared_counters():
    target = entity('nuclear_missile', 100)
    defenses = [entity('fortress', 2, health=5), entity('stone_wall', 3, health=6)]
    weapons = [{'id': 10, 'item': 'catapult', 'damage': 80}, {'id': 11, 'item': 'battering_ram', 'damage': 8}]
    result = combat.forecast(88, target, defenses, weapons=weapons)
    assert result['landed'] == 80
    assert [(hit['id'], hit['remaining']) for hit in result['defenses']] == [(2, 0), (3, 3)]
