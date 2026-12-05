"""The awards: the citizens a tournament recognizes when it ends."""

from datetime import timedelta

import pytest
from freezegun import freeze_time

from thenewboston.tribes import awards, services

from .test_country_economy import act, fresh, land, seed_goods

pytestmark = pytest.mark.django_db(transaction=True)


def country(tribe_id, *members):
    return {'id': tribe_id, 'members': [{'id': user_id, 'username': name} for user_id, name in members]}


def player(user_id, traded=0, **production):
    return {'id': user_id, 'username': f'player{user_id}', 'inventory': {}, 'production': production, 'traded': traded}


def claim(user_id, status='completed'):
    return {'kind': 'settle', 'item': 'land', 'status': status, 'user_id': user_id}


def game_state(tribes, players, jobs=()):
    return {'tribes': tribes, 'players': {str(row['id']): row for row in players}, 'jobs': list(jobs)}


def award(board, key):
    return next(row for row in board if row['key'] == key)


def test_every_award_counts_one_kind_of_work():
    state = game_state(
        [country(1, (1, 'ann'))],
        [
            player(
                1,
                traded=250,
                timber=30,
                stone=10,
                lumber=12,
                bread=3,
                house=2,
                farm=1,
                scorpion=2,
                catapult=1,
                barricade=2,
                fortress=1,
            )
        ],
        # A claim still under way has settled nothing
        [
            claim(1),
            claim(1),
            claim(1, 'working'),
            {'kind': 'gather', 'item': 'timber', 'status': 'completed', 'user_id': 1},
        ],
    )
    board = awards.board(state, 1)
    assert [row['key'] for row in board] == list(awards.AWARDS)
    assert {row['key']: row['you']['value'] for row in board} == {
        'gatherer': 40,
        'crafter': 15,
        'builder': 3,
        'trader': 250,
        'settler': 2,
        # Two scorpions of 12 damage and a catapult of 80
        'armorer': 104,
        # Two barricades of 30 defense and a fortress of 400
        'defender': 460,
    }
    assert all(
        row['leaders'] == [{'rank': 1, 'user_id': 1, 'tribe_id': 1, 'value': row['you']['value']}] for row in board
    )


def test_equal_figures_share_a_place_and_the_first_three_places_are_listed():
    state = game_state(
        [country(1, (1, 'zed'), (2, 'amy'), (3, 'cat')), country(2, (4, 'dan'), (5, 'eve'), (6, 'fay'))],
        [
            player(1, timber=50),
            player(2, timber=50),
            player(3, timber=20),
            player(4, timber=10),
            player(5, timber=5),
            player(6),
        ],
    )
    gatherer = award(awards.board(state, 5), 'gatherer')
    # The two who share first place are listed by name. Third place follows them, and fourth is not listed.
    assert gatherer['leaders'] == [
        {'rank': 1, 'user_id': 2, 'tribe_id': 1, 'value': 50},
        {'rank': 1, 'user_id': 1, 'tribe_id': 1, 'value': 50},
        {'rank': 3, 'user_id': 3, 'tribe_id': 1, 'value': 20},
    ]
    assert gatherer['winners'] == 2
    # A citizen with nothing to show is no contender
    assert gatherer['contenders'] == 5
    assert gatherer['you'] == {'rank': 5, 'value': 5}
    assert award(awards.board(state, 6), 'gatherer')['you'] == {'rank': None, 'value': 0}
    assert awards.winners(state) == {1: ['gatherer'], 2: ['gatherer']}
    # An award nobody worked for has no winner
    crafter = award(awards.board(state, 5), 'crafter')
    assert (crafter['leaders'], crafter['winners'], crafter['contenders']) == ([], 0, 0)


def test_a_wide_tie_is_counted_in_full_and_its_first_ten_are_listed():
    members = [(user_id, f'citizen{user_id:02}') for user_id in range(1, 13)]
    state = game_state(
        [country(1, *members)], [player(user_id) for user_id, _ in members], [claim(i) for i, _ in members]
    )
    settler = award(awards.board(state, 12), 'settler')
    assert [row['user_id'] for row in settler['leaders']] == list(range(1, 11))
    assert settler['winners'] == settler['contenders'] == 12
    assert settler['you'] == {'rank': 1, 'value': 1}


def test_only_citizens_hold_awards():
    # Player 2 made the most and belongs to no country: removed, or never placed in one
    state = game_state([country(1, (1, 'ann'))], [player(1, lumber=4), player(2, lumber=900)])
    crafter = award(awards.board(state, 2), 'crafter')
    assert crafter['leaders'] == [{'rank': 1, 'user_id': 1, 'tribe_id': 1, 'value': 4}]
    assert crafter['you'] is None
    assert awards.winners(state) == {1: ['crafter']}


def test_a_trade_counts_for_both_who_made_it_and_opening_stock_only_for_its_buyer(country_game):
    game = country_game
    alice, bob = game['alice'], game['bob']
    seed_goods(game, personal={'timber': 60})
    with freeze_time(game['start']):
        state = act(game, 'create_listing', kind='sell', item='timber', quantity=40, price=3, account='personal')
        listing = next(row for row in state['listings'] if row['user_id'] == alice.pk)
        act(game, 'fill_listing', user=bob, listing_id=listing['id'], quantity=10, account='personal')
        stock = next(row for row in state['listings'] if row['user_id'] is None and row['item'] == 'stone')
        act(game, 'fill_listing', user=bob, listing_id=stock['id'], quantity=4, account='personal')
    players = fresh(game).state['players']
    assert players[str(alice.pk)]['traded'] == 30
    assert players[str(bob.pk)]['traded'] == 30 + 4 * stock['price']


def test_the_awards_are_revealed_with_the_battle(country_game):
    game = country_game
    tournament, alice, bob = game['tournament'], game['alice'], game['bob']
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='wheat', hours=1, plot_id=land(game)['id'])
    with freeze_time(game['start'] + timedelta(hours=2)):
        # Nothing is told while the tournament is played, to the gatherer or to anyone else
        assert [services.get_state(reader, tournament.pk)['awards'] for reader in (alice, bob, None)] == [[], [], []]
    with freeze_time(tournament.ends_at):
        leaders = [{'rank': 1, 'user_id': alice.pk, 'tribe_id': 1, 'value': 10}]
        mine = award(services.get_state(alice, tournament.pk)['awards'], 'gatherer')
        assert mine == {
            'key': 'gatherer',
            'leaders': leaders,
            'winners': 1,
            'contenders': 1,
            'you': {'rank': 1, 'value': 10},
        }
        theirs = award(services.get_state(bob, tournament.pk)['awards'], 'gatherer')
        assert (theirs['leaders'], theirs['you']) == (leaders, {'rank': None, 'value': 0})
        public = award(services.get_state(None, tournament.pk)['awards'], 'gatherer')
        assert (public['leaders'], public['you']) == (leaders, None)
