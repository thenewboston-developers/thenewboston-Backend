"""AI victory supply drops share the match transaction and never reroll on reads."""

from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4

import pytest

from thenewboston.hearthfront import crafting, services
from thenewboston.hearthfront.alliance_models import CraftInventory, WarBattle
from thenewboston.hearthfront.models import Match, WalletEvent
from thenewboston.hearthfront.tests.helpers import create_player
from thenewboston.hearthfront.tests.test_victory_rewards import winning_match

pytestmark = pytest.mark.django_db


@pytest.fixture
def player():
    return create_player('supply-reward-player', 'Lanterns!And!Acorns!482')


@pytest.mark.parametrize('mode', ['skirmish', 'campaign'])
@pytest.mark.parametrize('completion', ['submit', 'expiry'])
def test_ai_victory_drops_one_supply_once_with_coins(player, mode, completion):
    match, _gary, resolve = winning_match(player, mode, completion)
    with patch('thenewboston.hearthfront.crafting.secrets.randbelow', side_effect=[0, 60]) as roll:
        result = resolve()
        for _ in range(3):
            assert services.get_match(player, match.id)['supply_rewards'] == result['supply_rewards']
        assert roll.call_count == 2
    assert result['supply_rewards'] == [{'material_id': 'ore', 'name': 'Iron Shards', 'amount': 1}]
    assert result['coin_reward'] == {'amount': 10}
    assert CraftInventory.objects.get(player=player).materials == {'ore': 1}
    match.refresh_from_db()
    assert match.state['_supply_rewards'] == result['supply_rewards']
    assert '_supply_rewards' not in result


@pytest.mark.parametrize('roll_value', [5000, 9999])
def test_no_drop_is_persisted_and_never_rerolled(player, roll_value):
    match, _gary, resolve = winning_match(player)
    with patch('thenewboston.hearthfront.crafting.secrets.randbelow', return_value=roll_value) as roll:
        assert resolve()['supply_rewards'] == []
        assert services.get_match(player, match.id)['supply_rewards'] == []
        assert roll.call_count == 1
    match.refresh_from_db()
    assert match.state['_supply_rewards'] == []
    assert not CraftInventory.objects.filter(player=player).exists()


@pytest.mark.parametrize(
    'weighted_roll,material', [(0, 'herbs'), (59, 'herbs'), (60, 'ore'), (89, 'ore'), (90, 'essence'), (99, 'essence')]
)
def test_weighted_drop_boundaries_and_last_winning_chance(player, weighted_roll, material):
    _match, _gary, resolve = winning_match(player)
    with patch('thenewboston.hearthfront.crafting.secrets.randbelow', side_effect=[4999, weighted_roll]):
        result = resolve()
    assert result['supply_rewards'][0]['material_id'] == material
    assert CraftInventory.objects.get(player=player).materials == {material: 1}


@pytest.mark.parametrize('outcome', ['loss', 'draw', 'concede'])
def test_losses_draws_and_concessions_never_roll_for_supplies(player, outcome):
    match, _gary, _resolve = winning_match(player)
    with patch('thenewboston.hearthfront.crafting.secrets.randbelow') as roll:
        if outcome == 'concede':
            result = services.concede_match(player, match.id)
        else:
            match.state['sides']['player']['fort'] = 0
            match.state['sides']['opponent']['fort'] = 0 if outcome == 'draw' else 20
            match.save(update_fields=['state'])
            result = services.submit_plan(player, match.id, {'round': match.state['round']})
        assert result['status'] == 'finished'
        assert result['winner'] != 'player'
        assert result['supply_rewards'] == []
        assert not roll.called
    assert not CraftInventory.objects.filter(player=player).exists()
    match.refresh_from_db()
    assert match.state['_supply_rewards'] == []


@pytest.mark.parametrize('failure', ['inventory_save', 'match_save'])
def test_failure_rolls_back_supply_inventory_match_and_coins_then_retry_rewards_once(player, failure):
    match, gary, resolve = winning_match(player)
    before_state = deepcopy(match.state)
    model = CraftInventory if failure == 'inventory_save' else Match
    with patch('thenewboston.hearthfront.crafting.secrets.randbelow', side_effect=[0, 0]):
        with patch.object(model, 'save', side_effect=RuntimeError('Simulated write failure')):
            with pytest.raises(RuntimeError, match='write failure'):
                resolve()
    match.refresh_from_db()
    player.account.refresh_from_db()
    gary.refresh_from_db()
    assert match.status == 'active' and match.state == before_state
    assert gary.matches == 0 and player.account.balance == 0
    assert not CraftInventory.objects.filter(player=player).exists()
    assert not WalletEvent.objects.filter(player=player, kind='battle_reward').exists()
    with patch('thenewboston.hearthfront.crafting.secrets.randbelow', side_effect=[0, 0]):
        result = resolve()
    assert result['supply_rewards'] == [{'material_id': 'herbs', 'name': 'Healing Herbs', 'amount': 1}]
    assert CraftInventory.objects.get(player=player).materials == {'herbs': 1}
    assert services.get_match(player, match.id)['supply_rewards'] == result['supply_rewards']


def test_historical_finished_match_is_not_retroactively_rewarded(player):
    match, _gary, resolve = winning_match(player)
    with patch('thenewboston.hearthfront.crafting.secrets.randbelow', return_value=9999):
        resolve()
    match.refresh_from_db()
    del match.state['_supply_rewards']
    match.save(update_fields=['state'])
    with patch('thenewboston.hearthfront.crafting.secrets.randbelow') as roll:
        assert services.get_match(player, match.id)['supply_rewards'] == []
        crafting.award_victory_supplies(match)
        assert not roll.called
    match.refresh_from_db()
    assert '_supply_rewards' not in match.state


def test_war_battle_is_never_eligible_for_supply_drops():
    battle = WarBattle(state={'status': 'finished', 'winner': 'player'})
    with patch('thenewboston.hearthfront.crafting.secrets.randbelow') as roll:
        crafting.award_victory_supplies(battle)
        assert not roll.called
    assert '_supply_rewards' not in battle.state


def test_active_match_has_no_reward_and_does_not_roll(player):
    result = services.start_match(player)
    match = Match.objects.get(pk=result['id'])
    with patch('thenewboston.hearthfront.crafting.secrets.randbelow') as roll:
        crafting.award_victory_supplies(match)
        assert not roll.called
    assert result['supply_rewards'] == []
    assert '_supply_rewards' not in match.state


def test_full_material_inventory_does_not_block_match_completion(player):
    CraftInventory.objects.create(player=player, materials={'herbs': services.MAX_COINS})
    match, _gary, resolve = winning_match(player)
    with patch('thenewboston.hearthfront.crafting.secrets.randbelow', side_effect=[0, 0]):
        result = resolve()
    assert result['status'] == 'finished' and result['coin_reward'] == {'amount': 10}
    assert result['supply_rewards'] == []
    assert CraftInventory.objects.get(player=player).materials == {'herbs': services.MAX_COINS}
    match.refresh_from_db()
    assert match.state['_supply_rewards'] == []


@pytest.mark.parametrize(
    'material,price', [('herbs', 3), ('ore', 6), ('essence', 12), ('linen', 4), ('resin', 8), ('moonstone', 15)]
)
def test_distinct_supply_prices_debit_the_exact_ledger_amount_once(player, material, price):
    services.grant_coins(player.user.username, 100)
    key = str(uuid4())
    result = crafting.buy_supplies(player, material, 3, key)
    assert crafting.buy_supplies(player, material, 3, key)['replayed']
    assert result['account']['balance'] == 100 - 3 * price
    assert result['materials'] == {material: 3}
    assert next(supply for supply in result['supplies'] if supply['id'] == material)['price'] == price
    assert list(WalletEvent.objects.filter(player=player, kind='craft_supplies').values_list('amount', flat=True)) == [
        -3 * price
    ]
    with pytest.raises(services.GameError, match='different transaction'):
        crafting.buy_supplies(player, material, 4, key)


def test_supply_purchase_failure_preserves_materials_and_coins(player):
    services.grant_coins(player.user.username, 11)
    with pytest.raises(services.GameError):
        crafting.buy_supplies(player, 'essence', 1, str(uuid4()))
    assert services.me(player)['account']['balance'] == 11
    assert not CraftInventory.objects.filter(player=player).exists()
