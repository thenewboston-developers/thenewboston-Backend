"""One order that fills several listings: a single account, a single answer, and all of it or none of it."""

from uuid import uuid4

import pytest
from django.db import transaction

from thenewboston.product_analytics.models import AnalyticsEvent
from thenewboston.tribes.models import ActionReceipt, MoneyEntry

from .test_gameplay import activity, give_goods
from .test_integrity import action, seed_army, snapshot

pytestmark = pytest.mark.django_db(transaction=True)


def stock(state, item):
    return next(row for row in state['listings'] if row['user_id'] is None and row['item'] == item)


def balance(wallet):
    wallet.refresh_from_db()
    return wallet.balance


def test_a_basket_of_listings_is_bought_as_one_order(active_game):
    game = active_game
    alice, tournament = game['alice'], game['tournament']
    before = snapshot(alice, tournament)
    timber, stone, coal = (stock(before, item) for item in ('timber', 'stone', 'coal'))
    cost = 20 * timber['price'] + 5 * stone['price'] + 3 * coal['price']

    state = action(
        alice,
        tournament,
        'fill_listings',
        account='personal',
        orders=[
            {'listing_id': timber['id'], 'quantity': 20},
            {'listing_id': stone['id'], 'quantity': 5},
            {'listing_id': coal['id'], 'quantity': 3},
        ],
    )

    assert state['viewer']['inventory'] == {'timber': 20, 'stone': 5, 'coal': 3}
    assert state['viewer']['wallet_balance'] == 1000 - cost
    assert balance(game['alice_wallet']) == 1000 - cost
    assert stock(state, 'timber')['quantity'] == timber['quantity'] - 20
    assert stock(state, 'stone')['quantity'] == stone['quantity'] - 5
    tournament.refresh_from_db()
    assert tournament.system_revenue == cost
    # One command and one receipt, but the record and the ledger stay itemized
    assert ActionReceipt.objects.filter(tournament=tournament, action='fill_listings').count() == 1
    assert MoneyEntry.objects.filter(tournament=tournament, reason='market_purchase').count() == 3
    assert activity(game)[-3:] == [
        f'Filled order #{timber["id"]} with the opening market: 20 timber at {timber["price"]} TNB each '
        f'({20 * timber["price"]} TNB paid from their wallet).',
        f'Filled order #{stone["id"]} with the opening market: 5 stone at {stone["price"]} TNB each '
        f'({5 * stone["price"]} TNB paid from their wallet).',
        f'Filled order #{coal["id"]} with the opening market: 3 coal at {coal["price"]} TNB each '
        f'({3 * coal["price"]} TNB paid from their wallet).',
    ]


def test_an_order_paid_from_the_treasury_fills_the_warehouse(active_game):
    game = active_game
    alice, tournament = game['alice'], game['tournament']
    action(alice, tournament, 'treasury_deposit', amount=100)
    before = snapshot(alice, tournament)
    timber, wheat = stock(before, 'timber'), stock(before, 'wheat')

    state = action(
        alice,
        tournament,
        'fill_listings',
        account='tribe',
        orders=[{'listing_id': timber['id'], 'quantity': 10}, {'listing_id': wheat['id'], 'quantity': 10}],
    )

    tribe = next(row for row in state['tribes'] if row['id'] == game['alice_tribe'])
    assert tribe['inventory'] == {'timber': 10, 'wheat': 10}
    assert tribe['treasury'] == 100 - 10 * timber['price'] - 10 * wheat['price']
    assert state['viewer']['inventory'] == {}
    assert balance(game['alice_wallet']) == 900


def test_a_retried_order_is_answered_from_its_receipt_and_charged_once(active_game):
    game = active_game
    alice, tournament = game['alice'], game['tournament']
    timber = stock(snapshot(alice, tournament), 'timber')
    request_id = uuid4()
    orders = [{'listing_id': timber['id'], 'quantity': 7}]

    for _ in range(2):
        state = action(alice, tournament, 'fill_listings', account='personal', orders=orders, request_id=request_id)

    assert state['viewer']['inventory'] == {'timber': 7}
    assert balance(game['alice_wallet']) == 1000 - 7 * timber['price']
    # The same receipt with a different basket is a different command
    action(
        alice,
        tournament,
        'fill_listings',
        account='personal',
        orders=[{'listing_id': timber['id'], 'quantity': 8}],
        request_id=request_id,
        expected=409,
    )


@pytest.mark.parametrize(
    'lines, message',
    (
        (lambda timber, stone: [(timber, 5), (stone, 100000)], 'Only {stone_left} left of stone at {stone_price} TNB'),
        (lambda timber, stone: [(timber, 5), (timber, 5)], 'Each listing can appear only once in an order.'),
        (lambda timber, stone: [(timber, 5), (stone, 0)], 'quantity must be a whole number from 1 to 1000000000.'),
    ),
)
def test_one_rejected_line_rejects_the_whole_order(active_game, lines, message):
    game = active_game
    alice, tournament = game['alice'], game['tournament']
    before = snapshot(alice, tournament)
    timber, stone = stock(before, 'timber'), stock(before, 'stone')

    error = action(
        alice,
        tournament,
        'fill_listings',
        account='personal',
        orders=[{'listing_id': listing['id'], 'quantity': quantity} for listing, quantity in lines(timber, stone)],
        expected=400,
    )

    assert error[0]['message'].startswith(message.format(stone_left=stone['quantity'], stone_price=stone['price']))
    after = snapshot(alice, tournament)
    assert after['viewer']['inventory'] == {}
    assert stock(after, 'timber')['quantity'] == timber['quantity']
    assert balance(game['alice_wallet']) == 1000
    assert not ActionReceipt.objects.filter(tournament=tournament, action='fill_listings').exists()
    assert not MoneyEntry.objects.filter(tournament=tournament, reason='market_purchase').exists()


def test_an_order_the_wallet_cannot_cover_buys_nothing(active_game):
    game = active_game
    alice, tournament = game['alice'], game['tournament']
    before = snapshot(alice, tournament)
    timber, hide = stock(before, 'timber'), stock(before, 'animal_hide')
    with transaction.atomic():
        game['alice_wallet'].balance = 10 * timber['price'] + 1
        game['alice_wallet'].save()

    error = action(
        alice,
        tournament,
        'fill_listings',
        account='personal',
        # The first line alone is affordable; the two together are not
        orders=[{'listing_id': timber['id'], 'quantity': 10}, {'listing_id': hide['id'], 'quantity': 1}],
        expected=400,
    )

    assert error[0]['message'] == 'Not enough TNB in your wallet.'
    after = snapshot(alice, tournament)
    assert after['viewer']['inventory'] == {}
    assert stock(after, 'timber')['quantity'] == timber['quantity']
    assert balance(game['alice_wallet']) == 10 * timber['price'] + 1


def test_a_listing_that_closed_names_itself_and_cancels_the_order(active_game):
    game = active_game
    alice, bob, tournament = game['alice'], game['bob'], game['tournament']
    give_goods(game, 'bob', iron_ore=4)
    sale = action(bob, tournament, 'create_listing', kind='sell', item='iron_ore', quantity=4, price=3)['listings'][-1]
    timber = stock(snapshot(alice, tournament), 'timber')
    action(bob, tournament, 'cancel_listing', listing_id=sale['id'])

    error = action(
        alice,
        tournament,
        'fill_listings',
        account='personal',
        orders=[{'listing_id': timber['id'], 'quantity': 2}, {'listing_id': sale['id'], 'quantity': 1}],
        expected=400,
    )

    assert error[0]['message'] == 'The listing for iron ore at 3 TNB each has closed. Nothing was traded.'
    assert snapshot(alice, tournament)['viewer']['inventory'] == {}
    assert balance(game['alice_wallet']) == 1000


def test_an_order_cannot_include_the_players_own_listing(active_game):
    game = active_game
    alice, tournament = game['alice'], game['tournament']
    give_goods(game, 'alice', iron_ore=4)
    sale = action(alice, tournament, 'create_listing', kind='sell', item='iron_ore', quantity=4, price=3)['listings'][
        -1
    ]
    timber = stock(snapshot(alice, tournament), 'timber')

    error = action(
        alice,
        tournament,
        'fill_listings',
        account='personal',
        orders=[{'listing_id': timber['id'], 'quantity': 2}, {'listing_id': sale['id'], 'quantity': 1}],
        expected=400,
    )

    assert error[0]['message'].startswith('You cannot fill your own listing')
    assert 'timber' not in snapshot(alice, tournament)['viewer']['inventory']
    assert balance(game['alice_wallet']) == 1000


@pytest.mark.parametrize(
    'orders',
    (None, [], 'everything', [7], [{'listing_id': 1, 'quantity': 1}] * 51, {'listing_id': 1, 'quantity': 1}),
)
def test_a_malformed_order_is_rejected(active_game, orders):
    game = active_game
    fields = {} if orders is None else {'orders': orders}

    error = action(game['alice'], game['tournament'], 'fill_listings', account='personal', expected=400, **fields)

    assert error[0]['message'] == 'orders must list from 1 to 50 listings.'
    assert balance(game['alice_wallet']) == 1000


def test_an_unknown_listing_or_account_is_rejected(active_game):
    game = active_game
    alice, tournament = game['alice'], game['tournament']
    timber = stock(snapshot(alice, tournament), 'timber')

    action(alice, tournament, 'fill_listings', orders=[{'listing_id': 999999, 'quantity': 1}], expected=404)
    error = action(
        alice,
        tournament,
        'fill_listings',
        account='bank',
        orders=[{'listing_id': timber['id'], 'quantity': 1}],
        expected=400,
    )

    assert error[0]['message'] == 'Choose a valid account.'
    assert balance(game['alice_wallet']) == 1000


def test_several_buy_orders_are_supplied_as_one_order(active_game):
    game = active_game
    alice, bob, tournament = game['alice'], game['bob'], game['tournament']
    give_goods(game, 'bob', coal=10, stone=10)
    coal = action(alice, tournament, 'create_listing', kind='buy', item='coal', quantity=5, price=6)['listings'][-1]
    action(alice, tournament, 'treasury_deposit', amount=100)
    stone = action(alice, tournament, 'create_listing', kind='buy', item='stone', quantity=8, price=4, account='tribe')[
        'listings'
    ][-1]

    state = action(
        bob,
        tournament,
        'fill_listings',
        account='personal',
        orders=[{'listing_id': coal['id'], 'quantity': 5}, {'listing_id': stone['id'], 'quantity': 6}],
    )

    assert state['viewer']['inventory'] == {'coal': 5, 'stone': 4}
    assert state['viewer']['wallet_balance'] == 1000 + 5 * 6 + 6 * 4
    owner = snapshot(alice, tournament)
    assert owner['viewer']['inventory'] == {'coal': 5}
    tribe = next(row for row in owner['tribes'] if row['id'] == game['alice_tribe'])
    assert tribe['inventory'] == {'stone': 6}
    # Both escrows paid out what was supplied: 30 TNB from the wallet's order, 24 TNB from the treasury's
    assert balance(game['alice_wallet']) == 1000 - 100 - 30
    assert tribe['treasury'] == 100 - 8 * 4
    assert activity(game, 'bob')[-2:] == [
        f'Filled order #{coal["id"]} with Iron Wolves: 5 coal at 6 TNB each (30 TNB paid into their wallet).',
        f'Filled order #{stone["id"]} with Iron Wolves: 6 stone at 4 TNB each (24 TNB paid into their wallet).',
    ]


def test_supplying_more_than_the_pack_holds_supplies_nothing(active_game):
    game = active_game
    alice, bob, tournament = game['alice'], game['bob'], game['tournament']
    give_goods(game, 'bob', coal=10, stone=2)
    coal = action(alice, tournament, 'create_listing', kind='buy', item='coal', quantity=5, price=6)['listings'][-1]
    stone = action(alice, tournament, 'create_listing', kind='buy', item='stone', quantity=8, price=4)['listings'][-1]

    error = action(
        bob,
        tournament,
        'fill_listings',
        account='personal',
        orders=[{'listing_id': coal['id'], 'quantity': 5}, {'listing_id': stone['id'], 'quantity': 6}],
        expected=400,
    )

    assert error[0]['message'] == 'Not enough stone in your pack.'
    assert snapshot(bob, tournament)['viewer']['inventory'] == {'coal': 10, 'stone': 2}
    assert balance(game['bob_wallet']) == 1000


def test_goods_and_soldiers_are_bought_together_and_each_batch_names_its_plot(active_game):
    game = active_game
    alice, bob, tournament = game['alice'], game['bob'], game['tournament']
    unit_id, _ = seed_army(game)
    created = action(
        alice, tournament, 'create_listing', kind='sell', item='catapult', unit_id=unit_id, quantity=6, price=20
    )
    catapults = next(row for row in created['listings'] if row['item'] == 'catapult')
    timber = stock(created, 'timber')
    plot = next(row for row in created['plots'] if row['tribe_id'] == game['bob_tribe'])
    goods = {'listing_id': timber['id'], 'quantity': 4}

    # A batch of soldiers has to be stationed somewhere, and without a plot nothing in the order is bought
    action(
        bob,
        tournament,
        'fill_listings',
        account='personal',
        orders=[goods, {'listing_id': catapults['id'], 'quantity': 2}],
        expected=400,
    )
    assert balance(game['bob_wallet']) == 1000
    state = action(
        bob,
        tournament,
        'fill_listings',
        account='personal',
        orders=[goods, {'listing_id': catapults['id'], 'quantity': 2, 'plot_id': plot['id']}],
    )

    bought = [unit for unit in state['units'] if unit['tribe_id'] == game['bob_tribe']]
    assert [(unit['item'], unit['quantity'], unit['plot_id']) for unit in bought] == [('catapult', 2, plot['id'])]
    assert state['viewer']['inventory'] == {'timber': 4}
    assert balance(game['bob_wallet']) == 1000 - 4 * timber['price'] - 40
    assert balance(game['alice_wallet']) == 1040


def test_an_order_counts_as_one_productive_action(active_game, settings):
    settings.POSTHOG_ENABLED = True
    game = active_game
    alice, tournament = game['alice'], game['tournament']
    before = snapshot(alice, tournament)

    action(
        alice,
        tournament,
        'fill_listings',
        account='personal',
        orders=[
            {'listing_id': stock(before, 'timber')['id'], 'quantity': 1},
            {'listing_id': stock(before, 'stone')['id'], 'quantity': 1},
        ],
    )

    succeeded = AnalyticsEvent.objects.get(event='tribes_action_succeeded')
    assert succeeded.properties['action'] == 'fill_listings'
    assert AnalyticsEvent.objects.get(event='tribes_first_productive_action').properties['action'] == 'fill_listings'
