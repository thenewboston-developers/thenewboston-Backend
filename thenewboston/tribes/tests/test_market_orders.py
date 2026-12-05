"""Multi-listing orders remain atomic and receipt-backed with capped storage."""

from uuid import uuid4

import pytest
from django.db import transaction

from thenewboston.tribes.models import ActionReceipt, MoneyEntry

from .test_gameplay import give_goods
from .test_integrity import action, snapshot

pytestmark = pytest.mark.django_db(transaction=True)


def stock(state, item):
    return next(row for row in state['listings'] if row['user_id'] is None and row['item'] == item)


def test_a_basket_fills_once_and_keeps_itemized_financial_receipts(active_game):
    game = active_game
    before = snapshot(game['alice'], game['tournament'])
    timber, stone = stock(before, 'timber'), stock(before, 'stone')
    orders = [{'listing_id': timber['id'], 'quantity': 7}, {'listing_id': stone['id'], 'quantity': 5}]
    request_id = uuid4()
    for _ in range(2):
        state = action(
            game['alice'], game['tournament'], 'fill_listings', account='personal', orders=orders, request_id=request_id
        )
    assert state['viewer']['inventory'] == {'timber': 7, 'stone': 5}
    assert state['viewer']['wallet_balance'] == 1000 - 7 * timber['price'] - 5 * stone['price']
    assert ActionReceipt.objects.filter(tournament=game['tournament'], action='fill_listings').count() == 1
    assert MoneyEntry.objects.filter(tournament=game['tournament'], reason='market_purchase').count() == 2
    action(
        game['alice'],
        game['tournament'],
        'fill_listings',
        account='personal',
        orders=orders[:1],
        request_id=request_id,
        expected=409,
    )


@pytest.mark.parametrize('failure', ['capacity', 'stock', 'duplicate', 'invalid', 'funds'])
def test_any_failed_basket_line_rolls_back_every_line(active_game, failure):
    game = active_game
    before = snapshot(game['alice'], game['tournament'])
    timber, stone = stock(before, 'timber'), stock(before, 'stone')
    orders = [{'listing_id': timber['id'], 'quantity': 10}, {'listing_id': stone['id'], 'quantity': 10}]
    if failure == 'capacity':
        give_goods(game, 'alice', coal=85)
    elif failure == 'stock':
        orders[1]['quantity'] = stone['quantity'] + 1
    elif failure == 'duplicate':
        orders[1]['listing_id'] = timber['id']
    elif failure == 'invalid':
        orders[1]['quantity'] = 0
    else:
        with transaction.atomic():
            game['alice_wallet'].balance = 25
            game['alice_wallet'].save()
    initial = snapshot(game['alice'], game['tournament'])
    action(game['alice'], game['tournament'], 'fill_listings', account='personal', orders=orders, expected=400)
    after = snapshot(game['alice'], game['tournament'])
    assert after['viewer']['inventory'] == initial['viewer']['inventory']
    assert after['viewer']['wallet_balance'] == initial['viewer']['wallet_balance']
    assert after['listings'] == initial['listings']
    assert not MoneyEntry.objects.filter(tournament=game['tournament']).exists()


def test_supply_buy_orders_checks_buyer_room_without_spending_escrow(active_game):
    game = active_game
    state = action(
        game['alice'],
        game['tournament'],
        'create_listing',
        account='personal',
        kind='buy',
        item='coal',
        quantity=10,
        price=7,
    )
    order = next(row for row in state['listings'] if row['kind'] == 'buy')
    give_goods(game, 'alice', timber=100)
    give_goods(game, 'bob', coal=10)
    action(
        game['bob'],
        game['tournament'],
        'fill_listing',
        listing_id=order['id'],
        account='personal',
        quantity=10,
        expected=400,
    )
    after = action(game['alice'], game['tournament'], 'cancel_listing', listing_id=order['id'])
    assert after['viewer']['wallet_balance'] == 1000
    assert snapshot(game['bob'], game['tournament'])['viewer']['inventory']['coal'] == 10


def test_personal_sales_pay_seller_wallet_and_country_sales_pay_treasury(active_game):
    game = active_game
    give_goods(game, 'alice', coal=10)
    state = action(
        game['alice'],
        game['tournament'],
        'create_listing',
        account='personal',
        kind='sell',
        item='coal',
        quantity=5,
        price=7,
    )
    listing = next(row for row in state['listings'] if row['user_id'] == game['alice_wallet'].owner_id)
    action(game['bob'], game['tournament'], 'fill_listing', listing_id=listing['id'], account='personal', quantity=5)
    assert snapshot(game['alice'], game['tournament'])['viewer']['wallet_balance'] == 1035
    action(
        game['alice'],
        game['tournament'],
        'transfer_items',
        source='personal',
        destination='tribe',
        item='coal',
        quantity=5,
    )
    state = action(
        game['alice'],
        game['tournament'],
        'create_listing',
        account='tribe',
        kind='sell',
        item='coal',
        quantity=5,
        price=2,
    )
    listing = next(row for row in state['listings'] if row['user_id'] == game['alice_wallet'].owner_id)
    action(game['bob'], game['tournament'], 'fill_listing', listing_id=listing['id'], account='personal', quantity=5)
    state = snapshot(game['alice'], game['tournament'])
    assert next(t for t in state['tribes'] if t['id'] == game['alice_tribe'])['treasury'] == 10
    assert state['viewer']['wallet_balance'] == 1035
