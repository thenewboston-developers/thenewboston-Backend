"""Material grants serialize with purchase and bank writers using the player lock."""

from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import connection

from thenewboston.hearthfront import alliances, crafting, services
from thenewboston.hearthfront.alliance_models import CraftInventory
from thenewboston.hearthfront.tests.helpers import create_player
from thenewboston.hearthfront.tests.test_concurrency import race
from thenewboston.hearthfront.tests.test_victory_rewards import winning_match

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def postgres_only():
    if connection.vendor != 'postgresql':
        pytest.skip('Supply races require PostgreSQL player row locks.')


def test_two_expiry_readers_grant_one_material_once():
    player = create_player('supply-reader-racer', 'Lanterns!And!Acorns!482')
    match, _gary, resolve = winning_match(player, completion='expiry')
    with patch('thenewboston.hearthfront.crafting.secrets.randbelow', side_effect=[0, 0]) as roll:
        assert race([resolve, resolve]) == ['success', 'success']
        assert roll.call_count == 2
    assert CraftInventory.objects.get(player=player).materials == {'herbs': 1}
    assert services.me(player)['account']['balance'] == 10
    match.refresh_from_db()
    assert match.state['_supply_rewards'][0]['amount'] == 1


def test_supply_purchase_and_victory_cannot_lose_each_others_inventory_update():
    player = create_player('supply-buyer-racer', 'Lanterns!And!Acorns!482')
    services.grant_coins(player.user.username, 100)
    _match, _gary, resolve = winning_match(player, completion='expiry')
    with patch('thenewboston.hearthfront.crafting.secrets.randbelow', side_effect=[0, 0]):
        assert race([resolve, lambda: crafting.buy_supplies(player, 'herbs', 2, str(uuid4()))]) == [
            'success',
            'success',
        ]
    assert CraftInventory.objects.get(player=player).materials == {'herbs': 3}
    assert services.me(player)['account']['balance'] == 104


def test_bank_deposit_and_victory_serialize_without_lock_order_inversion():
    player = create_player('supply-bank-racer', 'Lanterns!And!Acorns!482')
    team = alliances.create(player, 'Supply bankers')['alliance']
    CraftInventory.objects.create(player=player, materials={'herbs': 2})
    _match, _gary, resolve = winning_match(player, completion='expiry')
    with patch('thenewboston.hearthfront.crafting.secrets.randbelow', side_effect=[0, 0]):
        outcomes = race(
            [
                resolve,
                lambda: alliances.bank(
                    player,
                    team['id'],
                    direction='deposit',
                    kind='material',
                    material_id='herbs',
                    amount=2,
                    request_id=str(uuid4()),
                ),
            ]
        )
    assert outcomes == ['success', 'success']
    assert CraftInventory.objects.get(player=player).materials == {'herbs': 1}
    assert alliances.detail(player, team['id'])['alliance']['materials'] == {'herbs': 2}
