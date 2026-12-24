"""War ownership, private plans, finite campaigns and isolated bank settlement."""

import json
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import Client, override_settings
from django.utils import timezone

from thenewboston.hearthfront import alliance_wars as wars, catalog, services
from thenewboston.hearthfront.alliance_models import (
    Alliance,
    AllianceMembership,
    AllianceWar,
    CraftProject,
    WarBattle,
    WarParticipant,
)
from thenewboston.hearthfront.models import Card, Match, PlayerImage, WalletEvent
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db


def ready_alliance(name, size=2, coins=200):
    alliance = Alliance.objects.create(name=name, name_key=name.lower(), state='ready', bank_coins=coins)
    players = []
    for index in range(size):
        player = create_player(f'{name}-{index}', 'War!Lantern!Forests!792')
        AllianceMembership.objects.create(alliance=alliance, player=player, war_deck=services.collection(player))
        players.append(player)
    return alliance, players


@pytest.fixture
def armies():
    first, first_players = ready_alliance('Acorns')
    second, second_players = ready_alliance('Birches', coins=350)
    return first, first_players, second, second_players


def declared(armies):
    first, first_players, second, second_players = armies
    result = wars.declare_war(first_players[0], second.id)
    return AllianceWar.objects.get(pk=result['id']), first_players, second_players


def started(armies):
    war, first, second = declared(armies)
    result = wars.start_battle(first[0], war.id, second[0].id)
    return war, WarBattle.objects.get(pk=result['id']), first, second


def move_to_lane(state, side, definition='gary-the-gnome', lane=0):
    board = state['sides'][side]
    for zone in ('hand', 'deck'):
        card = next((card for card in board[zone] if card['definition_id'] == definition), None)
        if card:
            board[zone].remove(card)
            board['lanes'][lane] = card
            return card
    raise AssertionError('Test card missing')


def fast_round(battle):
    battle.state['round'], battle.state['energy'] = 8, 8
    battle.save(update_fields=['state'])


def finish_by_concession(leader, war, enemies):
    for enemy in enemies:
        battle = wars.start_battle(leader, war.id, enemy.id)
        wars.concede_battle(enemy, battle['id'])


def test_declaration_ignores_legacy_snapshots_and_refills_actual_shared_deck(armies):
    first, players, second, opponents = armies
    players[0].cards.update(xp=99)
    players[0].deck = []
    players[0].save(update_fields=['deck'])
    # Legacy snapshots are deliberately stale; neither their cards nor levels
    # may enter a new battle, even when resuming a war from the old release.
    member = AllianceMembership.objects.get(player=opponents[0])
    member.war_deck = deepcopy(AllianceMembership.objects.get(player=players[0]).war_deck)
    member.save(update_fields=['war_deck'])
    war = wars.declare_war(players[0], second.id)
    players[0].refresh_from_db()
    assert len(players[0].deck) == 24
    assert len(players[0].deck_refill['added_cards']) == 24
    assert len(WarParticipant.objects.get(war_id=war['id'], player=players[0]).deck) == 24
    battle = wars.start_battle(players[0], war['id'], opponents[0].id)
    stored = WarBattle.objects.get(pk=battle['id'])
    left = list(wars._cards({'sides': {'player': stored.state['sides']['player']}}))
    right = list(wars._cards({'sides': {'opponent': stored.state['sides']['opponent']}}))
    assert {card['xp'] for card in left} == {99}
    assert {card['xp'] for card in right} == {0}
    assert not {card['id'] for card in left} & {card['id'] for card in right}
    assert first.active_war_id is None  # The original Python object is not mutated.


@pytest.mark.parametrize('field,value', [('state', 'peaceful'), ('bank_coins', 199)])
def test_both_alliances_must_be_ready_with_minimum_bank(armies, field, value):
    first, players, second, _ = armies
    setattr(second, field, value)
    second.save(update_fields=[field])
    with pytest.raises(services.GameError):
        wars.declare_war(players[0], second.id)
    assert not AllianceWar.objects.exists()
    first.refresh_from_db()
    assert first.state == 'ready' and first.active_war_id is None


def test_declaration_cannot_be_blocked_with_missing_shared_or_legacy_deck(armies):
    first, players, second, opponents = armies
    member = AllianceMembership.objects.get(player=opponents[1])
    member.war_deck = []
    member.save(update_fields=['war_deck'])
    opponents[1].deck = opponents[1].deck[:-1]
    opponents[1].save(update_fields=['deck'])
    wars.declare_war(players[0], second.id)
    opponents[1].refresh_from_db()
    assert len(opponents[1].deck) == 24
    assert AllianceWar.objects.filter(status='active').count() == 1
    with pytest.raises(services.GameError, match='ready'):
        wars.declare_war(players[0], second.id)


def test_empty_ready_defender_loses_without_becoming_an_immune_bank(armies):
    first, players, second, opponents = armies
    AllianceMembership.objects.filter(alliance=second).delete()
    result = wars.declare_war(players[0], second.id)
    assert result['status'] == 'finished' and result['winner_alliance_id'] == str(first.id)
    first.refresh_from_db()
    second.refresh_from_db()
    assert (first.bank_coins, second.bank_coins) == (550, 0)
    assert first.state == second.state == 'peaceful'


def test_battle_starts_without_defender_approval_and_only_owners_can_view_or_plan(armies):
    war, battle, players, opponents = started(armies)
    deadline = battle.deadline
    assert wars.get_battle(opponents[0])['id'] == str(battle.id)
    for actor in (players[1], opponents[1]):
        with pytest.raises(services.GameError, match='not found'):
            wars.get_battle(actor, battle.id)
        with pytest.raises(services.GameError, match='not found'):
            wars.submit_plan(actor, battle.id, {'round': 1})
    for challenger, target in ((players[0], opponents[1]), (players[1], opponents[0])):
        with pytest.raises(services.GameError, match='free'):
            wars.start_battle(challenger, war.id, target.id)
    battle.refresh_from_db()
    assert battle.deadline == deadline


def test_one_commit_locks_plan_both_commits_resolve_and_replays_keep_hands_private(armies):
    _, battle, players, opponents = started(armies)
    assert wars.submit_plan(players[0], battle.id, {'round': 1})['submitted']
    for draft in (False, True):
        with pytest.raises(services.GameError, match='locked'):
            wars.submit_plan(players[0], battle.id, {'round': 1}, draft=draft)
    defender = wars.get_battle(opponents[0], battle.id)
    assert defender['round'] == 1 and not defender['submitted'] and defender['opponent_submitted']
    assert defender['draft_plan'] == {} and 'plans' not in defender
    result = wars.submit_plan(opponents[0], battle.id, {'round': 1})
    assert result['round'] == 2 and not result['submitted']
    battle.refresh_from_db()
    for side, actor in (('player', players[0]), ('opponent', opponents[0])):
        public = wars.get_battle(actor, battle.id)
        enemy = 'opponent' if side == 'player' else 'player'
        assert 'hand' in public['sides']['player'] and 'hand' not in public['sides']['opponent']
        assert 'deck' not in public['sides']['player']
        assert {card['id'] for card in public['sides']['player']['remaining_deck']} == {
            card['id'] for card in battle.state['sides'][side]['deck']
        }
        assert 'remaining_deck' not in public['sides']['opponent']
        assert 'remaining_deck' not in json.dumps(public['replay'])
        assert 'hand' in public['replay']['before']['sides']['player']
        assert 'hand' not in public['replay']['before']['sides']['opponent']
        serialized = json.dumps(public)
        for card in battle.state['sides'][enemy]['hand'] + battle.state['sides'][enemy]['deck']:
            assert card['id'] not in serialized


def test_defender_can_only_order_own_cards_and_nested_replay_sides_are_normalized(armies):
    _, battle, players, opponents = started(armies)
    first = move_to_lane(battle.state, 'player')
    second = move_to_lane(battle.state, 'opponent')
    fast_round(battle)
    with pytest.raises(services.GameError, match='your characters'):
        wars.submit_plan(opponents[0], battle.id, {'round': 8, 'orders': {first['id']: 'attack'}})
    wars.submit_plan(players[0], battle.id, {'round': 8, 'orders': {first['id']: 'attack'}})
    result = wars.submit_plan(opponents[0], battle.id, {'round': 8, 'orders': {second['id']: 'attack'}})
    reveal = next(event for event in result['replay']['events'] if event['type'] == 'reveal')
    assert second['id'] in reveal['plans']['player']['orders']
    assert first['id'] in reveal['plans']['opponent']['orders']
    attack = next(event for event in result['replay']['events'] if event.get('card_id') == second['id'])
    assert attack['side'] == 'player' and attack['target_side'] == 'opponent'


def test_deadline_uses_saved_draft_but_offline_opponent_does_not_deploy(armies):
    _, battle, players, opponents = started(armies)
    card = move_to_lane(battle.state, 'player')
    fast_round(battle)
    wars.submit_plan(players[0], battle.id, {'round': 8, 'orders': {card['id']: 'attack'}}, draft=True)
    WarBattle.objects.filter(pk=battle.id).update(deadline=timezone.now() - timedelta(seconds=1))
    result = wars.get_battle(opponents[0], battle.id)
    assert result['sides']['player']['fort'] == catalog.FORT_HEALTH - card['attack']
    assert result['sides']['player']['lanes'] == [None] * catalog.LANE_COUNT
    reveal = next(event for event in result['replay']['events'] if event['type'] == 'reveal')
    assert reveal['plans']['player']['placements'] == []


def test_real_victory_never_changes_personal_cards_coins_statistics_or_ranked_matches(armies):
    _, battle, players, opponents = started(armies)
    first = move_to_lane(battle.state, 'player')
    first['xp'] = 2  # A normal victory would level up and change the replay's stats.
    battle.state['sides']['opponent']['fort'] = 2
    item = catalog.make_card('ward', card_id='war-test-ward')
    battle.state['sides']['player']['hand'].append(item)
    fast_round(battle)
    before_cards = list(Card.objects.order_by('id').values())
    before_decks = [deepcopy(player.deck) for player in players + opponents]
    wars.submit_plan(
        players[0],
        battle.id,
        {
            'round': 8,
            'orders': {first['id']: 'attack'},
            'items': [{'card_id': item['id'], 'target_id': first['id']}],
        },
    )
    result = wars.submit_plan(opponents[0], battle.id, {'round': 8})
    assert result['winner'] == 'opponent' and result['status'] == 'finished'
    assert result['coin_reward'] is None and result['xp_awards'] == {'player': [], 'opponent': []}
    assert result['supply_rewards'] == []
    winner_card = result['sides']['opponent']['lanes'][0]
    assert (winner_card['xp'], winner_card['level'], winner_card['max_health']) == (2, 1, 3)
    assert any(card['id'] == item['id'] for card in result['sides']['opponent']['spent'])
    assert list(Card.objects.order_by('id').values()) == before_cards
    for player, deck in zip(players + opponents, before_decks, strict=True):
        player.refresh_from_db()
        player.account.refresh_from_db()
        assert player.deck == deck and player.account.balance == 0
    assert not Match.objects.exists() and not WalletEvent.objects.exists()


def test_winner_reuses_full_deck_and_fort_loser_eliminated_then_all_bank_loot_moves_once(armies):
    first, players, second, opponents = armies
    first.materials, second.materials = {'wood': 2}, {'wood': 3}
    first.items, second.items = {'ward': 1}, {'ward': 2}
    first.save(update_fields=['materials', 'items'])
    second.save(update_fields=['materials', 'items'])
    war, battle, players, opponents = started(armies)
    project = CraftProject.objects.create(
        alliance=second,
        created_by=opponents[0],
        recipe_id='ward',
        output_definition_id='ward',
        ingredients={'wood': 2},
        duration_seconds=300,
        progress_seconds=40,
    )
    wars.concede_battle(opponents[0], battle.id)
    loser = WarParticipant.objects.get(war=war, player=opponents[0])
    assert loser.eliminated_at and loser.active_battle_id is None
    with pytest.raises(services.GameError, match='surviving'):
        wars.start_battle(opponents[0], war.id, players[0].id)
    next_battle = wars.start_battle(players[0], war.id, opponents[1].id)
    assert next_battle['sides']['player']['fort'] == catalog.FORT_HEALTH
    assert next_battle['sides']['player']['hand_count'] + next_battle['sides']['player']['deck_count'] == 24
    wars.concede_battle(opponents[1], next_battle['id'])
    for _ in range(2):
        wars.get_war(players[0], war.id)
        wars.advance_wars()
    first.refresh_from_db()
    second.refresh_from_db()
    project.refresh_from_db()
    war.refresh_from_db()
    assert war.winner_id == first.id and war.loot['coins'] == 350
    assert (first.bank_coins, second.bank_coins) == (550, 0)
    assert first.materials == {'wood': 5} and not second.materials
    assert first.items == {'ward': 3} and not second.items
    assert project.alliance_id == first.id and project.progress_seconds == 40
    assert first.state == second.state == 'peaceful' and first.cooldown_until > timezone.now()


def test_final_battle_draw_eliminates_both_and_banks_are_retained():
    first, players = ready_alliance('Cedar', size=1)
    second, opponents = ready_alliance('Dew', size=1, coins=400)
    war, battle, _, _ = started((first, players, second, opponents))
    battle.state['round'], battle.state['energy'] = 16, 8
    battle.state['sides']['player']['fort'] = battle.state['sides']['opponent']['fort'] = 1
    battle.save(update_fields=['state'])
    wars.submit_plan(players[0], battle.id, {'round': 16})
    result = wars.submit_plan(opponents[0], battle.id, {'round': 16})
    assert result['winner'] == 'draw'
    war.refresh_from_db()
    assert war.status == 'finished' and war.winner_id is None and war.finish_reason == 'both_eliminated'
    first.refresh_from_db()
    second.refresh_from_db()
    assert (first.bank_coins, second.bank_coins) == (200, 400)
    assert not war.participants.filter(eliminated_at__isnull=True).exists()


def test_leaving_forfeits_battle_and_lock_survives_rejoining_another_alliance(armies):
    war, battle, players, opponents = started(armies)
    first, _, second, _ = armies
    wars.forfeit_member(players[0], first)
    member = AllianceMembership.objects.get(player=players[0])
    member.delete()
    battle.refresh_from_db()
    assert battle.state['winner'] == 'opponent'
    participant = WarParticipant.objects.get(war=war, player=players[0])
    assert participant.elimination_reason == 'left_alliance'
    third, allies = ready_alliance('Elm')
    fourth, _ = ready_alliance('Fir')
    AllianceMembership.objects.create(player=players[0], alliance=third, war_deck=services.collection(players[0]))
    with pytest.raises(services.GameError, match='committed'):
        wars.declare_war(allies[0], fourth.id)
    wars.forfeit_member(players[1], first)
    participant.refresh_from_db()
    assert participant.cooldown_until and participant.cooldown_until > timezone.now()
    with pytest.raises(services.GameError, match='committed'):
        wars.declare_war(allies[0], fourth.id)


def test_idle_expiry_draws_and_existing_battles_finish_without_reopening_challenges(armies):
    war, battle, players, opponents = started(armies)
    expired = timezone.now() - timedelta(seconds=1)
    AllianceWar.objects.filter(pk=war.id).update(deadline=expired)
    with pytest.raises(services.GameError, match='no longer'):
        wars.start_battle(players[1], war.id, opponents[1].id)
    assert wars.get_war(players[0], war.id)['status'] == 'active'
    wars.concede_battle(opponents[0], battle.id)
    war.refresh_from_db()
    assert war.status == 'finished' and war.winner_id is None
    assert war.deadline == expired and war.finish_reason == 'deadline'


def test_elimination_resets_idle_window_without_extending_absolute_cap(armies, settings):
    settings.BATTLE_ALLIANCE_WAR_IDLE_SECONDS = 10
    settings.BATTLE_ALLIANCE_WAR_MAX_SECONDS = 15
    war, battle, players, opponents = started(armies)
    at = war.created_at + timedelta(seconds=9)
    with patch('thenewboston.hearthfront.alliance_wars.timezone.now', return_value=at):
        wars.concede_battle(opponents[0], battle.id)
    war.refresh_from_db()
    assert war.deadline == war.created_at + timedelta(seconds=15)
    assert war.last_elimination_at == at
    wars.advance_wars(war.deadline)
    war.refresh_from_db()
    assert war.status == 'finished' and war.finish_reason == 'deadline'


def test_no_input_battles_end_through_siege_with_worker_ticks(armies):
    war, battle, players, opponents = started(armies)
    for _ in range(16):
        wars.tick_wars(battle.deadline)
        battle.refresh_from_db()
        if battle.status == 'finished':
            break
    assert battle.status == 'finished' and battle.state['winner'] == 'draw'
    assert battle.state['round'] == 16
    assert all(event['type'] != 'place' for event in battle.state['log'])
    assert war.participants.filter(eliminated_at__isnull=False).count() == 2


def test_failed_loot_settlement_rolls_back_battle_casualty_and_banks_then_retries_once(armies):
    first, players, second, opponents = armies
    war, battle, players, opponents = started(armies)
    wars.concede_battle(opponents[0], battle.id)
    last = wars.start_battle(players[0], war.id, opponents[1].id)
    original_save = Alliance.save

    def fail_winning_bank(alliance, *args, **kwargs):
        if alliance.pk == first.pk and alliance.state == 'peaceful':
            raise RuntimeError('Simulated bank persistence failure')
        return original_save(alliance, *args, **kwargs)

    with patch.object(Alliance, 'save', fail_winning_bank):
        with pytest.raises(RuntimeError, match='persistence failure'):
            wars.concede_battle(opponents[1], last['id'])
    war.refresh_from_db()
    battle = WarBattle.objects.get(pk=last['id'])
    participant = WarParticipant.objects.get(war=war, player=opponents[1])
    first.refresh_from_db()
    second.refresh_from_db()
    assert war.status == battle.status == battle.state['status'] == 'active'
    assert not participant.eliminated_at and participant.active_battle_id == battle.id
    assert (first.bank_coins, second.bank_coins) == (200, 350)
    assert not war.loot
    wars.concede_battle(opponents[1], battle.id)
    wars.concede_battle(opponents[1], battle.id)
    first.refresh_from_db()
    second.refresh_from_db()
    assert (first.bank_coins, second.bank_coins) == (550, 0)


def test_ordinary_match_can_continue_independently_of_a_war_battle(armies):
    _, players, _, _ = armies
    ordinary = services.start_match(players[0])
    _, battle, players, opponents = started(armies)
    wars.concede_battle(opponents[0], battle.id)
    assert services.get_match(players[0], ordinary['id'])['status'] == 'active'
    assert services.get_match(players[0])['id'] == ordinary['id']


def test_leaving_after_expired_winning_round_does_not_mark_a_finished_war_casualty():
    first, players = ready_alliance('Grove', size=1)
    second, opponents = ready_alliance('Hollow', size=1)
    war, battle, _, _ = started((first, players, second, opponents))
    attacker = move_to_lane(battle.state, 'player')
    battle.state['sides']['opponent']['fort'] = 2
    fast_round(battle)
    wars.submit_plan(players[0], battle.id, {'round': 8, 'orders': {attacker['id']: 'attack'}}, draft=True)
    WarBattle.objects.filter(pk=battle.id).update(deadline=timezone.now() - timedelta(seconds=1))
    wars.forfeit_member(players[0], first)
    war.refresh_from_db()
    participant = WarParticipant.objects.get(war=war, player=players[0])
    assert war.status == 'finished' and war.winner_id == first.id
    assert participant.eliminated_at is None


@override_settings(ROOT_URLCONF='thenewboston.hearthfront.war_urls')
def test_api_current_shape_and_cross_owner_access(armies):
    _, battle, players, opponents = started(armies)
    client = Client()
    assert client.get('/war-battles/current').status_code == 401
    client.force_login(opponents[0].user)
    response = client.get('/war-battles/current')
    assert response.status_code == 200 and response.json()['match']['id'] == str(battle.id)
    client.force_login(players[1].user)
    assert client.get('/war-battles/current').json() == {'match': None}
    assert client.get(f'/war-battles/{battle.id}').status_code == 404


def test_war_roster_includes_public_avatars(armies):
    war, first, second = declared(armies)
    picture = PlayerImage.objects.create(player=first[0], kind='avatar', content=b'public avatar', width=1, height=1)
    result = wars.war_json(war, first[0])
    members = {member['player_id']: member for team in result['teams'] for member in team['members']}
    assert members[first[0].pk]['avatar_url'] == f'/api/hearthfront/media/{first[0].pk}/avatar/{picture.version}'
    assert members[second[0].pk]['avatar_url'] is None
