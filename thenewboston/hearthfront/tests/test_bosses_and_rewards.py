"""Chapter boss rules, victory coins, per-card XP results, and continuing a chapter."""

import random
from copy import deepcopy

import pytest
from django.db import transaction

from thenewboston.hearthfront import campaign, editions, engine, replays, services
from thenewboston.hearthfront.models import ChapterProgress, Match, PlayerCrest, WalletEvent
from thenewboston.hearthfront.tests.helpers import create_player
from thenewboston.hearthfront.tests.test_engine import battle, card, deck


def boss_battle(ability, round_number):
    state = engine.new_match(deck(), rng=random.Random(7), boss=ability)
    state['round'] = round_number
    state['energy'] = min(round_number, 8)
    for board in state['sides'].values():
        for zone in ('hand', 'deck', 'bench', 'fallen', 'spent'):
            board[zone] = []
    engine._prepare_boss_round(state)
    return state


def attacks(state, side=None):
    return [event for event in state['log'] if event['type'] == 'attack' and (side is None or event['side'] == side)]


def test_unknown_boss_is_rejected():
    with pytest.raises(engine.PlanError, match='Unknown boss'):
        engine.new_match(deck(), rng=random.Random(1), boss='tax_audit')


def test_orbital_barrier_weakens_only_player_attacks_in_its_lane_and_moves_each_round():
    state = boss_battle('orbital_barrier', 5)
    assert state['boss']['lane'] == 0
    player, enemy = state['sides']['player'], state['sides']['opponent']
    player['lanes'][:3] = [
        card('megan-the-archer', '-a'),
        card('megan-the-archer', '-b'),
        card('howard-the-tax-collector'),
    ]
    enemy['lanes'][:2] = [card('big-doug-the-innkeeper', '-a'), card('big-doug-the-innkeeper', '-b')]
    result = engine.resolve_round(
        state,
        {'orders': {'megan-the-archer-a': 'attack', 'megan-the-archer-b': 'attack'}},
        {'orders': {'big-doug-the-innkeeper-a': 'attack'}},
    )
    shielded, open_lane = attacks(result, 'player')
    assert (shielded['lane'], shielded['raw_damage'], shielded['barrier_prevented'], shielded['amount']) == (0, 4, 2, 2)
    assert (open_lane['lane'], open_lane['amount']) == (1, 4) and 'barrier_prevented' not in open_lane
    # The boss's own attack in the shielded lane is not weakened.
    assert attacks(result, 'opponent')[0]['amount'] == 1
    assert [card['health'] for card in result['sides']['opponent']['lanes'][:2]] == [7, 5]
    assert result['boss']['lane'] == 1
    # The barrier covers the fort behind its lane too, and applies before Guard.
    wrapped = boss_battle('orbital_barrier', 4)
    assert wrapped['boss']['lane'] == 3
    wrapped['sides']['player']['lanes'][3] = card('howard-the-tax-collector')
    wrapped['sides']['player']['lanes'][2] = card('tiffany-the-fire-witch')
    wrapped['sides']['opponent']['lanes'][2] = card('big-doug-the-innkeeper')
    after = engine.resolve_round(
        wrapped,
        {'orders': {'howard-the-tax-collector': 'attack', 'tiffany-the-fire-witch': 'attack'}},
        {'orders': {'big-doug-the-innkeeper': 'guard'}},
    )
    fort_hit = next(event for event in attacks(after, 'player') if event['lane'] == 3)
    assert (fort_hit['target_type'], fort_hit['barrier_prevented'], fort_hit['amount']) == ('fort', 2, 4)
    guarded = next(event for event in attacks(after, 'player') if event['lane'] == 2)
    assert 'barrier_prevented' not in guarded and guarded['guard_prevented'] == 2
    assert after['boss']['lane'] == 0


def test_barrier_mitigation_order_is_barrier_then_guard_then_ward():
    state = boss_battle('orbital_barrier', 1)
    state['round'], state['energy'] = 5, 5
    state['sides']['player']['lanes'][0] = card('tiffany-the-fire-witch')
    state['sides']['opponent']['lanes'][0] = card('big-doug-the-innkeeper')
    result = engine.resolve_round(
        state,
        {'orders': {'tiffany-the-fire-witch': 'attack'}},
        {'orders': {'big-doug-the-innkeeper': 'guard'}},
    )
    hit = attacks(result, 'player')[0]
    # Tiffany's 5 loses 2 to the barrier, then Guard halves 3 to 2 (rounding up).
    assert (hit['raw_damage'], hit['barrier_prevented'], hit['guard_prevented'], hit['amount']) == (5, 2, 1, 2)


def test_neural_surge_strikes_highest_printed_attack_on_even_rounds():
    state = boss_battle('neural_surge', 2)
    assert state['boss']['surging'] is True
    lanes = state['sides']['player']['lanes']
    lanes[0] = card('gary-the-gnome')
    lanes[1] = card('tiffany-the-fire-witch')
    lanes[3] = card('priya-the-storm-shaman')
    rage = card('rage-brew', '-player')
    state['sides']['player']['hand'] = [rage]
    # Rage Brew raises Gary to 4 this round, but printed Attack chooses the target.
    result = engine.resolve_round(state, {'items': [{'card_id': rage['id'], 'target_id': 'gary-the-gnome'}]}, {})
    strike = attacks(result, 'opponent')[0]
    assert strike['source_type'] == 'fort' and strike['card_id'] is None
    assert strike['card_name'] == 'Neural Surge' and strike['card_element'] == 'lightning'
    # Tiffany and Priya tie at 5 Attack; the leftmost is struck and falls.
    assert (strike['target_id'], strike['lane'], strike['amount']) == ('tiffany-the-fire-witch', 1, 3)
    assert any(event['type'] == 'death' and event['card_id'] == 'tiffany-the-fire-witch' for event in result['log'])
    assert result['boss']['surging'] is False
    charging = engine.resolve_round(result, {}, {})
    assert not [event for event in attacks(charging) if event['round'] == 3]
    assert charging['boss']['surging'] is True


def test_neural_surge_respects_guard_shares_ward_and_needs_a_target():
    state = boss_battle('neural_surge', 4)
    lanes = state['sides']['player']['lanes']
    lanes[1] = card('howard-the-tax-collector')
    ward = card('ward', '-player')
    state['sides']['player']['hand'] = [ward]
    state['sides']['opponent']['lanes'][1] = card('steve-the-goose', '-enemy')
    result = engine.resolve_round(
        state,
        {'items': [{'card_id': ward['id'], 'target_id': 'howard-the-tax-collector'}]},
        {'orders': {'steve-the-goose-enemy': 'attack'}},
    )
    goose, surge = attacks(result, 'opponent')
    # One Ward (3) is shared: the goose's 3 uses it all, so the surge lands in full.
    assert (goose['shield_absorbed'], goose['amount']) == (3, 0)
    assert (surge['shield_absorbed'], surge['amount']) == (0, 3)
    assert result['sides']['player']['lanes'][1]['health'] == 1

    guarded = boss_battle('neural_surge', 6)
    guarded['sides']['player']['lanes'][2] = card('bruce-the-bear')
    result = engine.resolve_round(guarded, {'orders': {'bruce-the-bear': 'guard'}}, {})
    surge = attacks(result, 'opponent')[0]
    assert (surge['guard_prevented'], surge['amount']) == (1, 2)

    empty = boss_battle('neural_surge', 2)
    assert not attacks(engine.resolve_round(empty, {}, {}))


def test_grand_finale_empowers_boss_characters_once_including_new_arrivals():
    state = boss_battle('grand_finale', 5)
    assert state['boss']['active'] is False and state['boss']['threshold'] == 12
    state['sides']['opponent']['fort'] = 14
    state['sides']['opponent']['lanes'][0] = card('gary-the-gnome', '-enemy')
    state['sides']['opponent']['hand'] = [card('steve-the-goose', '-enemy')]
    state['sides']['player']['lanes'][1] = card('howard-the-tax-collector')
    result = engine.resolve_round(state, {'orders': {'howard-the-tax-collector': 'attack'}}, {})
    assert result['sides']['opponent']['fort'] == 8
    finale = [event for event in result['log'] if event['type'] == 'boss']
    assert len(finale) == 1
    assert finale[0]['ability'] == 'grand_finale' and finale[0]['card_ids'] == ['gary-the-gnome-enemy']
    assert result['boss']['active'] is True
    public = engine.public_state(result)
    assert public['sides']['opponent']['lanes'][0]['effective_attack'] == 3
    assert public['boss']['active'] is True

    later = engine.resolve_round(result, {}, {'placements': [{'card_id': 'steve-the-goose-enemy', 'lane': 2}]})
    arrival = next(event for event in later['log'] if event['type'] == 'place')
    assert arrival['match_attack_bonus'] == 1
    assert later['sides']['opponent']['lanes'][2]['match_attack_bonus'] == 1
    assert sum(event['type'] == 'boss' for event in later['log']) == 1


def test_grand_finale_waits_for_threshold_and_never_triggers_on_a_finished_battle():
    healthy = boss_battle('grand_finale', 5)
    healthy['sides']['player']['lanes'][0] = card('gary-the-gnome')
    result = engine.resolve_round(healthy, {'orders': {'gary-the-gnome': 'attack'}}, {})
    assert result['sides']['opponent']['fort'] == 23 and result['boss']['active'] is False
    fallen = boss_battle('grand_finale', 5)
    fallen['sides']['opponent']['fort'] = 5
    fallen['sides']['player']['lanes'][0] = card('howard-the-tax-collector')
    result = engine.resolve_round(fallen, {'orders': {'howard-the-tax-collector': 'attack'}}, {})
    assert result['status'] == 'finished' and not any(event['type'] == 'boss' for event in result['log'])


def test_boss_replay_events_and_duration():
    previous = boss_battle('neural_surge', 2)
    previous['sides']['player']['lanes'][0] = card('tiffany-the-fire-witch')
    resolved = engine.resolve_round(previous, {}, {})
    replay = replays.build(previous, resolved)
    surge = [event for event in replay['events'] if event.get('source_type') == 'fort']
    assert len(surge) == 1 and surge[0]['target_id'] == 'tiffany-the-fire-witch'
    assert replay['before']['boss']['surging'] is True


def test_finish_reports_xp_for_each_deployed_character():
    state = battle()
    player = state['sides']['player']
    player['lanes'][0] = card('gary-the-gnome', xp=2)
    player['bench'] = [card('steve-the-goose')]
    player['fallen'] = [card('megan-the-archer', xp=5)]
    player['hand'] = [card('frank-the-dwarf')]
    finished = engine.concede(state, 'opponent')
    awards = {award['card_id']: award for award in finished['xp_awards']['player']}
    assert set(awards) == {'gary-the-gnome', 'steve-the-goose', 'megan-the-archer'}
    assert awards['gary-the-gnome'] == {
        'card_id': 'gary-the-gnome',
        'definition_id': 'gary-the-gnome',
        'name': 'Gary the Gnome',
        'element': 'nature',
        'fallen': False,
        'xp_before': 2,
        'xp_after': 4,
        'xp_gained': 2,
        'level_before': 1,
        'level_after': 2,
    }
    assert awards['steve-the-goose']['xp_gained'] == 2
    assert awards['megan-the-archer']['fallen'] is True and awards['megan-the-archer']['xp_gained'] == 0
    assert finished['xp_awards']['opponent'] == []
    assert engine.public_state(finished)['xp_awards']['player'][0]['card_id'] == 'gary-the-gnome'


@pytest.mark.django_db
class TestVictoryRewards:
    @pytest.fixture
    def player(self):
        return create_player('reward-keeper', 'Glittering!Parade!Coins77')

    def finish(self, player, match_id, winner='player'):
        with transaction.atomic():
            match = services.locked_match(player, match_id)
            if winner == 'draw':
                match.state = engine._finish(deepcopy(match.state), 'draw', 'fort_destroyed')
            else:
                match.state = engine.concede(match.state, 'opponent' if winner == 'player' else 'player')
            services.apply_match_updates(match)
        return services.get_match(player, match_id)

    def test_every_victory_credits_the_reward_once_and_other_endings_credit_nothing(self, player):
        reward = services.rules()['win_reward']
        assert reward == 10
        won = self.finish(player, services.start_match(player)['id'])
        assert won['coin_reward'] == {'amount': reward}
        assert won['stage_cleared'] is None and 'next_stage' not in won
        player.account.refresh_from_db()
        assert player.account.balance == reward
        event = WalletEvent.objects.get(player=player)
        assert (event.kind, event.amount, event.reference, event.description) == (
            'battle_reward',
            reward,
            won['id'],
            'Victory reward',
        )
        with transaction.atomic():
            match = services.locked_match(player, won['id'])
            services.award_victory_coins(match)
        player.account.refresh_from_db()
        assert player.account.balance == reward
        for ending in ('opponent', 'draw'):
            result = self.finish(player, services.start_match(player)['id'], ending)
            assert result['coin_reward'] is None
        player.account.refresh_from_db()
        assert player.account.balance == reward
        assert WalletEvent.objects.filter(player=player).count() == 1
        second = self.finish(player, services.start_match(player)['id'])
        assert second['coin_reward'] == {'amount': reward}
        player.account.refresh_from_db()
        assert player.account.balance == 2 * reward
        assert services.me(player)['settings']['win_reward'] == reward

    def test_reward_setting_can_disable_victory_coins(self, player, settings):
        settings.BATTLE_WIN_REWARD = 0
        result = self.finish(player, services.start_match(player)['id'])
        assert result['coin_reward'] is None
        assert not WalletEvent.objects.filter(player=player).exists()

    @pytest.mark.parametrize(
        'edition_id,ability,required',
        [
            ('oddwick', 'grand_finale', None),
            ('starfall', 'orbital_barrier', 'oddwick'),
            ('neon-nexus', 'neural_surge', 'starfall'),
        ],
    )
    def test_only_stage_five_faces_the_chapter_boss(self, player, edition_id, ability, required):
        if required:
            PlayerCrest.objects.create(player=player, edition_id=required)
        ChapterProgress.objects.create(player=player, edition_id=edition_id, completed_stages=4)
        fourth = services.start_match(player, edition_id, 4)
        assert 'boss' not in fourth
        services.concede_match(player, fourth['id'])
        boss = services.start_match(player, edition_id, 5)
        assert boss['boss']['ability'] == boss['boss']['id'] == ability
        assert boss['boss']['name'] == engine.BOSS_ABILITIES[ability]['name']
        assert boss['boss']['description'] and boss['boss']['summary']
        snapshot = Match.objects.get(pk=boss['id']).state['_balance_snapshot']
        assert snapshot['boss']['ability'] == ability
        stages = campaign.campaign_json(player)['chapters']
        stage_five = next(chapter for chapter in stages if chapter['edition_id'] == edition_id)['stages'][4]
        assert stage_five['boss_ability']['id'] == ability
        assert all(stage['boss_ability'] is None for stage in editions.chapter_stages(edition_id)[:4])
        assert 'boss' not in services.match_json(Match.objects.get(pk=fourth['id']))

    def test_skirmish_never_has_a_boss_and_final_chapter_has_no_next_stage(self, player):
        skirmish = services.start_match(player)
        assert 'boss' not in skirmish
        services.concede_match(player, skirmish['id'])
        PlayerCrest.objects.create(player=player, edition_id='starfall')
        ChapterProgress.objects.create(player=player, edition_id='neon-nexus', completed_stages=4)
        final = self.finish(player, services.start_match(player, 'neon-nexus', 5)['id'])
        assert final['crest_earned']['edition_id'] == 'neon-nexus'
        assert final['stage_cleared']['boss'] is True
        assert final['next_stage'] is None
        lost = self.finish(player, services.start_match(player, 'neon-nexus', 2)['id'], 'opponent')
        assert lost['next_stage'] is None and lost['stage_cleared'] is None

    def test_replayed_stage_continues_to_the_following_stage(self, player):
        ChapterProgress.objects.create(player=player, edition_id='oddwick', completed_stages=3)
        replay = self.finish(player, services.start_match(player, 'oddwick', 2)['id'])
        assert replay['stage_cleared']['first_clear'] is False
        assert replay['next_stage']['stage_number'] == 3
        assert [stage['completed'] for stage in replay['chapter_path']] == [True, True, True, False, False]
        assert replay['chapter_path'][4]['is_boss'] is True
