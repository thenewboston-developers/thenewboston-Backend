"""The public trade log: every filled listing, who was on each side, and the log of earlier trades read back from the
country records."""

from datetime import timedelta
from importlib import import_module

import pytest
from django.apps import apps
from django.utils import timezone

from thenewboston.tribes import services
from thenewboston.tribes.models import Activity, MarketTrade

from .test_gameplay import give_goods
from .test_integrity import action, client_for, snapshot

pytestmark = pytest.mark.django_db(transaction=True)

backfill = import_module('thenewboston.tribes.migrations.0017_market_trades').backfill
merge_twins = import_module('thenewboston.tribes.migrations.0018_merge_country_purchase_twins').merge


def stock(state, item):
    return next(row for row in state['listings'] if row['user_id'] is None and row['item'] == item)


def own_listing(state, user_id, item, kind='sell'):
    return next(
        row
        for row in state['listings']
        if row['user_id'] == user_id and row['item'] == item and row['kind'] == kind and row['quantity']
    )


def trades(tournament, **params):
    response = client_for().get('/api/tribes/trades', {'tournament_id': tournament.pk, **params})
    assert response.status_code == 200, response.data
    return response.data


def side(user, tribe_id, account):
    return {'user_id': user.pk, 'username': user.username, 'avatar': None, 'tribe_id': tribe_id, 'account': account}


def trade_every_way(game):
    """Fill listings of every shape the market has, so that each kind of record entry is written."""
    alice, bob, tournament = game['alice'], game['bob'], game['tournament']
    alice_id = game['alice_wallet'].owner_id
    state = snapshot(alice, tournament)
    timber, wheat = stock(state, 'timber'), stock(state, 'wheat')
    # From the opening market, for the player and for the country
    action(bob, tournament, 'fill_listing', listing_id=timber['id'], account='personal', quantity=3)
    action(alice, tournament, 'treasury_deposit', amount=200)
    action(alice, tournament, 'fill_listing', listing_id=wheat['id'], account='tribe', quantity=10)
    # A player's own goods, and the country's, bought by a player of another country
    give_goods(game, 'alice', coal=20, stone=30)
    state = action(
        alice, tournament, 'create_listing', account='personal', kind='sell', item='coal', quantity=8, price=3
    )
    coal = own_listing(state, alice_id, 'coal')
    action(alice, tournament, 'transfer_items', source='personal', destination='tribe', item='stone', quantity=30)
    state = action(
        alice, tournament, 'create_listing', account='tribe', kind='sell', item='stone', quantity=30, price=2
    )
    stone = own_listing(state, alice_id, 'stone')
    # One order of three lines: the second and third are each followed by the entry the other country gets
    action(
        bob,
        tournament,
        'fill_listings',
        account='personal',
        orders=[
            {'listing_id': timber['id'], 'quantity': 1},
            {'listing_id': coal['id'], 'quantity': 5},
            {'listing_id': stone['id'], 'quantity': 12},
        ],
    )
    # Requests: a player's own, then the country's, each supplied by a player of another country
    give_goods(game, 'bob', fish=9, timber=20)
    state = action(
        alice, tournament, 'create_listing', account='personal', kind='buy', item='fish', quantity=9, price=4
    )
    fish = own_listing(state, alice_id, 'fish', 'buy')
    action(bob, tournament, 'fill_listing', listing_id=fish['id'], account='personal', quantity=9)
    state = action(alice, tournament, 'create_listing', account='tribe', kind='buy', item='timber', quantity=4, price=5)
    request = own_listing(state, alice_id, 'timber', 'buy')
    action(bob, tournament, 'fill_listing', listing_id=request['id'], account='personal', quantity=4)
    # Bob's country sells into a request of Alice's own
    action(bob, tournament, 'transfer_items', source='personal', destination='tribe', item='timber', quantity=10)
    state = action(
        alice, tournament, 'create_listing', account='personal', kind='buy', item='timber', quantity=2, price=6
    )
    request = own_listing(state, alice_id, 'timber', 'buy')
    action(bob, tournament, 'fill_listing', listing_id=request['id'], account='tribe', quantity=2)
    # Bob buys for his country: the rest of Alice's own coal, then some of her country's stone
    action(bob, tournament, 'treasury_deposit', amount=100)
    action(bob, tournament, 'fill_listing', listing_id=coal['id'], account='tribe', quantity=3)
    action(bob, tournament, 'fill_listing', listing_id=stone['id'], account='tribe', quantity=6)


def test_every_fill_is_logged_with_both_sides_and_the_log_is_public(active_game):
    game = active_game
    trade_every_way(game)
    alice_user, bob_user = game['alice_wallet'].owner, game['bob_wallet'].owner
    us, india = game['alice_tribe'], game['bob_tribe']
    log = trades(game['tournament'])
    rows = [
        (row['item'], row['quantity'], row['price'], row['total'], row['buyer'], row['seller'])
        for row in reversed(log['results'])
    ]
    timber, wheat = (stock(snapshot(game['alice'], game['tournament']), item)['price'] for item in ('timber', 'wheat'))
    assert rows == [
        ('timber', 3, timber, 3 * timber, side(bob_user, india, 'personal'), None),
        ('wheat', 10, wheat, 10 * wheat, side(alice_user, us, 'tribe'), None),
        ('timber', 1, timber, timber, side(bob_user, india, 'personal'), None),
        ('coal', 5, 3, 15, side(bob_user, india, 'personal'), side(alice_user, us, 'personal')),
        ('stone', 12, 2, 24, side(bob_user, india, 'personal'), side(alice_user, us, 'tribe')),
        ('fish', 9, 4, 36, side(alice_user, us, 'personal'), side(bob_user, india, 'personal')),
        ('timber', 4, 5, 20, side(alice_user, us, 'tribe'), side(bob_user, india, 'personal')),
        ('timber', 2, 6, 12, side(alice_user, us, 'personal'), side(bob_user, india, 'tribe')),
        ('coal', 3, 3, 9, side(bob_user, india, 'tribe'), side(alice_user, us, 'personal')),
        ('stone', 6, 2, 12, side(bob_user, india, 'tribe'), side(alice_user, us, 'tribe')),
    ]
    assert log['count'] == 10
    assert log['volume'] == sum(row[3] for row in rows)
    assert log['next_before'] is None
    assert all(row['created_at'] for row in log['results'])


def test_the_log_pages_back_from_the_newest_trade(active_game, monkeypatch):
    game = active_game
    monkeypatch.setattr(services, 'TRADES_PAGE', 3)
    trade_every_way(game)
    first = trades(game['tournament'])
    assert [row['id'] for row in first['results']] == sorted((row['id'] for row in first['results']), reverse=True)
    assert len(first['results']) == 3
    assert first['next_before'] == first['results'][-1]['id']
    seen = [row['id'] for row in first['results']]
    page = first
    while page['next_before']:
        page = trades(game['tournament'], before=page['next_before'])
        seen += [row['id'] for row in page['results']]
        # The totals always cover the whole tournament
        assert (page['count'], page['volume']) == (first['count'], first['volume'])
    assert seen == sorted(MarketTrade.objects.values_list('pk', flat=True), reverse=True)


def test_the_log_is_refused_for_unknown_retired_or_malformed_tournaments(active_game):
    tournament = active_game['tournament']
    client = client_for()
    assert client.get('/api/tribes/trades', {'tournament_id': tournament.pk + 1}).status_code == 404
    assert client.get('/api/tribes/trades').status_code == 400
    assert client.get('/api/tribes/trades', {'tournament_id': tournament.pk, 'before': 0}).status_code == 400
    assert trades(tournament) == {'results': [], 'next_before': None, 'count': 0, 'volume': 0}
    tournament.gameplay_retired_at = timezone.now()
    tournament.save(update_fields=['gameplay_retired_at'])
    assert client.get('/api/tribes/trades', {'tournament_id': tournament.pk}).status_code == 404


def test_trades_made_before_the_log_are_read_back_from_the_country_records(active_game):
    game = active_game
    trade_every_way(game)
    fields = [
        'item',
        'quantity',
        'price',
        'total',
        'buyer_id',
        'buyer_tribe_id',
        'buyer_account',
        'seller_id',
        'seller_tribe_id',
        'seller_account',
    ]
    logged = list(MarketTrade.objects.order_by('pk').values(*fields))
    # The record never said which citizen listed a country's goods (the stone) or asked for goods for it (four timber)
    logged[4]['seller_id'] = logged[6]['buyer_id'] = logged[9]['seller_id'] = None
    made = list(MarketTrade.objects.order_by('pk').values_list('created_at', flat=True))
    MarketTrade.objects.all().delete()
    # Entries of other kinds in between are passed over
    Activity.objects.create(
        tournament=game['tournament'], tribe_id=game['alice_tribe'], text='The country was founded.', topic='market'
    )
    backfill(apps, None)
    assert list(MarketTrade.objects.order_by('pk').values(*fields)) == logged
    assert not MarketTrade.objects.exclude(listing_id=None).exists()
    restored = list(MarketTrade.objects.order_by('pk').values_list('created_at', flat=True))
    assert len(restored) == len(made)
    assert all(abs(a - b) < timedelta(seconds=1) for a, b in zip(restored, made))


def test_read_back_starts_after_a_restart_and_skips_sentences_it_cannot_read(active_game):
    game = active_game
    tournament = game['tournament']
    bob = game['bob_wallet'].owner
    rows = [
        Activity.objects.create(tournament=tournament, tribe_id=game['bob_tribe'], user=bob, text=text, topic='market')
        for text in (
            # A trade from before the tournament was restarted
            'bought 4 timber from the market for 8 TNB.',
            'bought 3 unicorns from the market for 9 TNB.',
            'bought 3 timber from the market for 10 TNB.',
            'listed 5 coal from their pack for sale at 3 TNB each.',
        )
    ]
    tournament.refresh_from_db()
    tournament.state['activity_start_id'] = rows[1].pk
    tournament.save(update_fields=['state'])
    Activity.objects.create(
        tournament=tournament,
        tribe_id=game['bob_tribe'],
        user=bob,
        text='bought 1,200 iron ore and a pickaxe from the market for 2 TNB.',
        topic='market',
    )
    backfill(apps, None)
    assert not MarketTrade.objects.exists()


def test_a_country_purchase_read_back_twice_is_merged(active_game):
    game = active_game
    tournament = game['tournament']
    alice, bob = game['alice_wallet'].owner, game['bob_wallet'].owner
    us, india = game['alice_tribe'], game['bob_tribe']
    now = timezone.now()

    def trade(buyer_tribe_id, buyer_account, seller_tribe_id, seconds=0, **fields):
        return MarketTrade.objects.create(
            tournament=tournament,
            item='coal',
            quantity=5,
            price=3,
            total=15,
            buyer=bob,
            buyer_tribe_id=buyer_tribe_id,
            buyer_account=buyer_account,
            seller=alice,
            seller_tribe_id=seller_tribe_id,
            seller_account='personal',
            created_at=now + timedelta(seconds=seconds),
            **fields,
        )

    # What 0017 first wrote for Bob buying Alice's coal for India: his entry, then the one Alice's country got
    purchase = trade(india, 'tribe', india)
    twin = trade(us, 'personal', us)
    # The same shape too late to be the same trade, and a trade logged as it happened
    later = trade(india, 'tribe', india, seconds=30)
    later_twin = trade(us, 'personal', us, seconds=40)
    live = trade(india, 'tribe', india, seconds=60, listing_id=7)
    live_twin = trade(us, 'personal', us, seconds=60, listing_id=8)
    merge_twins(apps, None)
    assert not MarketTrade.objects.filter(pk=twin.pk).exists()
    purchase.refresh_from_db()
    assert (purchase.buyer_tribe_id, purchase.buyer_account, purchase.seller_tribe_id) == (india, 'tribe', us)
    kept = MarketTrade.objects.filter(pk__in=[later.pk, later_twin.pk, live.pk, live_twin.pk])
    assert sorted(kept.values_list('seller_tribe_id', flat=True)) == sorted([india, india, us, us])
