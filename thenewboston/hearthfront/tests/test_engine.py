"""Pure rules tests: no database, network, or controller required."""

import json
import random
import unittest
from copy import deepcopy

from thenewboston.hearthfront import catalog, engine


def card(definition_id, suffix='', **kwargs):
    return catalog.make_card(definition_id, card_id=definition_id + suffix, **kwargs)


def deck(prefix='player-'):
    return [
        catalog.make_card(definition_id, card_id=f'{prefix}{i}-{copy}', starter=True)
        for i, definition_id in enumerate(catalog.STARTER_IDS)
        for copy in range(2)
    ]


def battle(round_number=8):
    state = engine.new_match(deck(), rng=random.Random(7))
    state['round'] = round_number
    state['energy'] = min(round_number, 8)
    for board in state['sides'].values():
        for zone in ('hand', 'deck', 'bench', 'fallen', 'spent'):
            board[zone] = []
    return state


class CatalogTests(unittest.TestCase):
    def test_starter_deck_is_playable_and_not_tradeable(self):
        cards = catalog.starter_cards()
        self.assertEqual(len(cards), 24)
        self.assertEqual(len({c['id'] for c in cards}), 24)
        self.assertTrue(all(c['starter'] and c['type'] == 'character' for c in cards))
        self.assertEqual(len({c['definition_id'] for c in cards}), 12)

    def test_level_bonus_is_small_and_capped(self):
        self.assertEqual(catalog.stats_for_level('gary-the-gnome', 5), {'attack': 3, 'max_health': 5})
        self.assertEqual(catalog.stats_for_level('gary-the-gnome', 10), {'attack': 5, 'max_health': 8})
        self.assertEqual(catalog.stats_for_level('gary-the-gnome', 99), catalog.stats_for_level('gary-the-gnome', 10))
        self.assertEqual(catalog.level_for_xp(100000), 10)
        self.assertEqual(catalog.make_card('gary-the-gnome', xp=3)['level'], 2)

    def test_levels_six_through_ten_each_add_one_stat(self):
        self.assertEqual(catalog.XP_THRESHOLDS[5:], (35, 48, 63, 80, 99))
        self.assertEqual(
            [catalog.level_for_xp(xp) for xp in (34, 35, 47, 48, 62, 63, 79, 80, 98, 99)],
            [5, 6, 6, 7, 7, 8, 8, 9, 9, 10],
        )
        totals = [catalog.stats_for_level('gary-the-gnome', level) for level in range(5, 11)]
        gains = [
            (after['max_health'] - before['max_health']) + (after['attack'] - before['attack'])
            for before, after in zip(totals, totals[1:])
        ]
        self.assertEqual(gains, [1, 1, 1, 1, 1])


class PlanningTests(unittest.TestCase):
    def test_seed_reproduces_match_and_does_not_change_deck(self):
        cards = deck()
        original = deepcopy(cards)
        first = engine.new_match(cards, rng=random.Random(22))
        second = engine.new_match(cards, rng=random.Random(22))
        self.assertEqual(first, second)
        self.assertEqual(cards, original)
        self.assertEqual(len(first['sides']['player']['hand']), 4)
        self.assertEqual(len(first['sides']['player']['deck']), 20)
        self.assertEqual(json.loads(json.dumps(first)), first)

    def test_each_battle_starts_at_full_health_without_resetting_progress(self):
        cards = deck()
        for value in cards:
            value['health'] = 0
            value['xp'] = 15
            value.pop('level')
            value['battles'], value['wins'] = 12, 7
        state = engine.new_match(cards, rng=random.Random(22))
        collection = engine.collection_updates(state)['cards']
        self.assertTrue(all(c['health'] == c['max_health'] for c in collection))
        self.assertTrue(all((c['xp'], c['level'], c['battles'], c['wins']) == (15, 4, 12, 7) for c in collection))
        self.assertTrue(all(c['health'] == 0 for c in cards))

    def test_rejects_invalid_deck_size_copy_limit_and_shared_ids(self):
        with self.assertRaises(engine.PlanError):
            engine.new_match(deck()[:-1])
        cards = deck()
        cards[-1] = card('gary-the-gnome', 'extra')
        with self.assertRaises(engine.PlanError):
            engine.new_match(cards)
        with self.assertRaises(engine.PlanError):
            engine.new_match(deck(), deck())

    def test_both_plans_validate_before_any_mutation(self):
        state = battle(2)
        gary = card('gary-the-gnome')
        state['sides']['player']['hand'] = [gary]
        original = deepcopy(state)
        with self.assertRaises(engine.PlanError):
            engine.resolve_round(
                state, {'placements': [{'card_id': gary['id'], 'lane': 0}]}, {'orders': {'not-my-card': 'attack'}}
            )
        self.assertEqual(state, original)

    def test_budget_includes_placement_and_same_round_attack(self):
        state = battle(1)
        gary = card('gary-the-gnome')
        state['sides']['player']['hand'] = [gary]
        plan = {'placements': [{'card_id': gary['id'], 'lane': 0}], 'orders': {gary['id']: 'attack'}}
        with self.assertRaises(engine.PlanError):
            engine.validate_plan(state, 'player', plan)
        state['round'] = 2
        self.assertEqual(engine.validate_plan(state, 'player', plan)['energy_spent'], 2)
        resolved = engine.resolve_round(state, plan, {})
        self.assertEqual(resolved['sides']['opponent']['fort'], 23)

    def test_bad_lane_and_duplicate_item_slots_are_rejected(self):
        state = battle()
        gary = card('gary-the-gnome')
        state['sides']['player']['hand'] = [gary]
        for lane in (-1, 4, True, '0'):
            with self.subTest(lane=lane), self.assertRaises(engine.PlanError):
                engine.validate_plan(state, 'player', {'placements': [{'card_id': gary['id'], 'lane': lane}]})
        ward1, ward2 = card('ward', '1'), card('ward', '2')
        state['sides']['player']['lanes'][0] = gary
        state['sides']['player']['hand'] = [ward1, ward2]
        with self.assertRaises(engine.PlanError):
            engine.validate_plan(
                state,
                'player',
                {
                    'items': [
                        {'card_id': ward1['id'], 'target_id': gary['id']},
                        {'card_id': ward2['id'], 'target_id': gary['id']},
                    ]
                },
            )

    def test_public_state_hides_enemy_hand_and_both_deck_orders(self):
        state = engine.new_match(deck(), rng=random.Random(3))
        public = engine.public_state(state)
        self.assertNotIn('hand', public['sides']['opponent'])
        for side in engine.SIDES:
            self.assertNotIn('deck', public['sides'][side])
            self.assertEqual(public['sides'][side]['deck_count'], 20)
            self.assertEqual(public['sides'][side]['hand_count'], 4)
        self.assertEqual(len(public['sides']['player']['hand']), 4)
        public['sides']['player']['hand'].clear()
        self.assertEqual(len(state['sides']['player']['hand']), 4)


class CombatTests(unittest.TestCase):
    def test_attacks_and_deaths_are_simultaneous_and_never_spill(self):
        state = battle()
        left, right = card('steve-the-goose', 'L'), card('steve-the-goose', 'R')
        state['sides']['player']['lanes'][0] = left
        state['sides']['opponent']['lanes'][0] = right
        result = engine.resolve_round(state, {'orders': {left['id']: 'attack'}}, {'orders': {right['id']: 'attack'}})
        self.assertEqual(result['destroyed_ids'], [])
        self.assertEqual(result['sides']['player']['fallen'][0]['id'], left['id'])
        self.assertEqual(result['sides']['opponent']['fallen'][0]['id'], right['id'])
        self.assertIsNone(result['sides']['player']['lanes'][0])
        self.assertIsNone(result['sides']['opponent']['lanes'][0])
        self.assertEqual(result['sides']['player']['fort'], 25)
        self.assertEqual(result['sides']['opponent']['fort'], 25)
        self.assertEqual(state['sides']['player']['lanes'][0]['health'], 1)

    def test_elements_guard_then_ward_and_temporary_cleanup(self):
        state = battle()
        attacker, defender, ward = card('dennis-the-dragon'), card('bruce-the-bear'), card('ward')
        state['sides']['player']['lanes'][0] = defender
        state['sides']['player']['hand'] = [ward]
        state['sides']['opponent']['lanes'][0] = attacker
        result = engine.resolve_round(
            state,
            {'items': [{'card_id': ward['id'], 'target_id': defender['id']}], 'orders': {defender['id']: 'guard'}},
            {'orders': {attacker['id']: 'attack'}},
        )
        # Fire > Nature: 7+1=8, Guard -> 4, Ward -> 1.
        saved = result['sides']['player']['lanes'][0]
        self.assertEqual(saved['health'], 5)
        self.assertNotIn('round_shield', saved)
        self.assertEqual(result['consumed_ids'], [ward['id']])
        self.assertNotIn(ward['id'], {c['id'] for c in engine.collection_updates(result)['cards']})

    def test_guard_rounds_up_odd_damage(self):
        state = battle()
        attacker, defender = card('frank-the-dwarf'), card('frank-the-dwarf', 'target')
        state['sides']['player']['lanes'][0] = defender
        state['sides']['opponent']['lanes'][0] = attacker
        result = engine.resolve_round(
            state, {'orders': {defender['id']: 'guard'}}, {'orders': {attacker['id']: 'attack'}}
        )
        self.assertEqual(result['sides']['player']['lanes'][0]['health'], 3)

    def test_items_heal_before_combat_boost_expires_and_rest_heals_two_for_dale(self):
        state = battle()
        dale, foe = card('old-man-dale-the-druid', health=1), card('gary-the-gnome')
        potion, brew = card('healing-potion'), card('rage-brew')
        state['sides']['player']['lanes'][0] = dale
        state['sides']['player']['hand'] = [potion, brew]
        state['sides']['opponent']['lanes'][0] = foe
        result = engine.resolve_round(
            state,
            {
                'items': [
                    {'card_id': potion['id'], 'target_id': dale['id']},
                    {'card_id': brew['id'], 'target_id': dale['id']},
                ]
            },
            {'orders': {foe['id']: 'attack'}},
        )
        saved = result['sides']['player']['lanes'][0]
        self.assertEqual(saved['health'], 4)  # 1+3 potion+2 Rest-2 Attack.
        self.assertEqual(saved['attack'], 1)
        self.assertNotIn('round_boost', saved)
        self.assertEqual(len(result['consumed_ids']), 2)

    def test_rage_brew_changes_attack_only_for_this_round(self):
        state = battle()
        gary, brew = card('gary-the-gnome'), card('rage-brew')
        state['sides']['player']['lanes'][0] = gary
        state['sides']['player']['hand'] = [brew]
        result = engine.resolve_round(
            state, {'items': [{'card_id': brew['id'], 'target_id': gary['id']}], 'orders': {gary['id']: 'attack'}}, {}
        )
        self.assertEqual(result['sides']['opponent']['fort'], 21)
        self.assertEqual(result['sides']['player']['lanes'][0]['attack'], 2)

    def test_retreat_leaves_lane_open_and_cannot_be_replayed(self):
        state = battle()
        gary, frank = card('gary-the-gnome'), card('frank-the-dwarf')
        state['sides']['player']['lanes'][0] = gary
        state['sides']['opponent']['lanes'][0] = frank
        result = engine.resolve_round(state, {'orders': {gary['id']: 'retreat'}}, {'orders': {frank['id']: 'attack'}})
        self.assertEqual(result['sides']['player']['fort'], 22)
        self.assertEqual(result['sides']['player']['bench'][0]['health'], 3)
        with self.assertRaises(engine.PlanError):
            engine.validate_plan(result, 'player', {'placements': [{'card_id': gary['id'], 'lane': 0}]})

    def test_linda_counts_both_sides_deaths_after_simultaneous_combat(self):
        state = battle()
        linda = card('linda-the-lich')
        left, right = card('steve-the-goose', 'L'), card('steve-the-goose', 'R')
        state['sides']['player']['lanes'][:2] = [left, linda]
        state['sides']['opponent']['lanes'][0] = right
        result = engine.resolve_round(
            state, {'orders': {left['id']: 'attack', linda['id']: 'attack'}}, {'orders': {right['id']: 'attack'}}
        )
        self.assertEqual(result['sides']['player']['lanes'][1]['match_attack_bonus'], 2)
        self.assertEqual(result['sides']['opponent']['fort'], 22)  # New bonus begins next round.
        self.assertEqual(engine.public_state(result)['sides']['player']['lanes'][1]['effective_attack'], 5)

    def test_escalating_siege_always_ends_an_empty_match(self):
        state = battle(1)
        while state['status'] == 'active':
            state = engine.resolve_round(state, {}, {})
        self.assertEqual(state['round'], 16)
        self.assertEqual(state['winner'], 'draw')
        self.assertEqual([entry['amount'] for entry in state['log'] if entry['type'] == 'fatigue'], list(range(1, 8)))

    def test_exhausted_deck_stops_drawing(self):
        state = battle()
        result = engine.resolve_round(state, {}, {})
        self.assertEqual(result['sides']['player']['hand'], [])


class PersistenceTests(unittest.TestCase):
    def test_all_characters_remain_owned_and_recover_without_changing_battle_damage(self):
        state = battle()
        starter, normal = card('steve-the-goose', 'starter', starter=True), card('steve-the-goose', 'normal')
        state['sides']['player']['lanes'][0] = starter
        state['sides']['opponent']['lanes'][0] = normal
        result = engine.resolve_round(
            state, {'orders': {starter['id']: 'attack'}}, {'orders': {normal['id']: 'attack'}}
        )
        self.assertEqual(result['destroyed_ids'], [])
        self.assertEqual(engine.collection_updates(result)['cards'][0]['health'], starter['max_health'])
        self.assertEqual(result['sides']['player']['fallen'][0]['health'], 0)
        finished = engine.concede(result)
        restored = engine.collection_updates(finished)['cards'][0]
        self.assertEqual(restored['health'], restored['max_health'])
        self.assertEqual(restored['xp'], 0)
        self.assertEqual(engine.collection_updates(finished, 'opponent')['cards'][0]['id'], normal['id'])

    def test_surviving_deployed_and_bench_cards_gain_xp_but_unused_do_not(self):
        state = battle()
        used = card('gary-the-gnome', 'used', xp=1)
        used['battles'], used['wins'] = 5, 2
        benched, unused = card('frank-the-dwarf', 'bench', health=2), card('bruce-the-bear', 'hand')
        state['sides']['player']['lanes'][0] = used
        state['sides']['player']['bench'] = [benched]
        state['sides']['player']['hand'] = [unused]
        finished = engine.concede(state, 'opponent')
        cards = {card['id']: card for card in engine.collection_updates(finished)['cards']}
        self.assertEqual(cards[used['id']]['xp'], 3)
        self.assertEqual(cards[used['id']]['level'], 2)
        self.assertEqual(cards[used['id']]['health'], 4)
        self.assertEqual(cards[used['id']]['battles'], 6)
        self.assertEqual(cards[used['id']]['wins'], 3)
        self.assertEqual(cards[benched['id']]['xp'], 2)
        self.assertEqual(cards[benched['id']]['health'], cards[benched['id']]['max_health'])
        self.assertEqual(cards[unused['id']]['xp'], 0)

    def test_instant_concession_does_not_farm_experience(self):
        state = engine.new_match(deck(), rng=random.Random(9))
        result = engine.concede(state)
        self.assertTrue(all(card['xp'] == 0 for card in engine.collection_updates(result)['cards']))
        self.assertEqual(state['status'], 'active')
        with self.assertRaises(engine.PlanError):
            engine.concede(result)

    def test_finish_does_not_persist_linda_match_bonus(self):
        state = battle()
        linda = card('linda-the-lich')
        linda['match_attack_bonus'] = 8
        state['sides']['player']['lanes'][0] = linda
        saved = engine.collection_updates(engine.concede(state))['cards'][0]
        self.assertEqual(saved['attack'], 3)
        self.assertNotIn('match_attack_bonus', saved)


class HeuristicTests(unittest.TestCase):
    def test_ai_does_not_observe_enemy_hand_or_deck(self):
        state = engine.new_match(deck(), rng=random.Random(4))
        state['round'] = 8
        first = engine.heuristic_plan(state)
        state['sides']['player']['hand'] = [card('dennis-the-dragon')]
        state['sides']['player']['deck'] = []
        self.assertEqual(first, engine.heuristic_plan(state))

    def test_ai_can_plan_from_filtered_public_state(self):
        state = engine.new_match(deck(), rng=random.Random(5))
        self.assertEqual(engine.heuristic_plan(state), engine.heuristic_plan(engine.public_state(state, 'opponent')))

    def test_multiple_complete_matches_produce_only_legal_plans(self):
        for seed in range(20):
            state = engine.new_match(deck(), rng=random.Random(seed))
            while state['status'] == 'active':
                state = engine.resolve_round(
                    state, engine.heuristic_plan(state, 'player'), engine.heuristic_plan(state, 'opponent')
                )
            self.assertLessEqual(state['round'], 16)
            self.assertIn(state['winner'], ('player', 'opponent', 'draw'))


if __name__ == '__main__':
    unittest.main()
