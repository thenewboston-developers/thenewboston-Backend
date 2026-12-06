"""A citizen makes their own pack bigger with leather: more room at once, for them alone."""

from datetime import timedelta

import pytest
from freezegun import freeze_time
from rest_framework.exceptions import ValidationError

from thenewboston.tribes import services
from thenewboston.tribes.models import Activity
from thenewboston.tribes.rules import (
    MAX_PACK_LEVEL,
    PACK_CAPACITY,
    PACK_LEVEL_ROOM,
    PACK_UPGRADE,
    pack_capacity,
    pack_upgrade_cost,
)

from .test_country_economy import act, add_citizen, fresh, resource_plot, seed_goods


def own(state):
    return next(country for country in state['tribes'] if country['id'] == 1)


def player(game, user=None):
    return fresh(game).state['players'][str((user or game['alice']).pk)]


def test_every_pack_starts_at_level_one_and_the_catalog_says_how_packs_grow(country_game):
    game = country_game
    state = services.get_state(game['alice'], game['tournament'].pk)
    assert state['viewer']['pack_level'] == 1
    assert state['viewer']['storage'] == {'used': 0, 'capacity': PACK_CAPACITY}
    assert state['catalog']['pack_capacity'] == PACK_CAPACITY
    assert state['catalog']['pack_level_room'] == PACK_LEVEL_ROOM
    assert state['catalog']['max_pack_level'] == MAX_PACK_LEVEL
    assert state['catalog']['pack_upgrade'] == PACK_UPGRADE
    # Each level adds the same room, and going up costs once for each level the pack already has
    assert [pack_capacity(level) for level in (1, 2, 5)] == [100, 150, 300]
    assert [pack_upgrade_cost(level) for level in (1, 2, 4)] == [{'leather': 10}, {'leather': 20}, {'leather': 40}]
    # A signed-out reader has no pack
    assert services.get_state(None, game['tournament'].pk)['viewer'] is None


def test_an_upgrade_is_paid_in_leather_from_the_pack_and_makes_room_at_once(country_game):
    game = country_game
    seed_goods(game, inventory={'leather': 50}, personal={'leather': 35, 'stone': 60})
    with freeze_time(game['start']):
        state = act(game, 'upgrade_pack', source='personal', level=2)
        assert state['notice'] == 'Your pack is now level 2 and holds 150.'
        assert state['viewer']['pack_level'] == 2
        assert state['viewer']['inventory']['leather'] == 25
        assert state['viewer']['storage'] == {'used': 85, 'capacity': 150}
        # The country's leather was left alone, and nothing was queued
        assert own(state)['inventory']['leather'] == 50
        assert state['jobs'] == []
        # The next level costs twice as much. With no source named, the pack pays.
        state = act(game, 'upgrade_pack')
        assert state['viewer']['pack_level'] == 3
        assert state['viewer']['inventory']['leather'] == 5
        assert state['viewer']['storage'] == {'used': 65, 'capacity': 200}
    # The level is the player's own: it is kept with their pack, not with their country
    assert player(game)['pack_level'] == 3
    assert list(
        Activity.objects.filter(tournament=game['tournament'], tribe_id=1, topic='stores')
        .order_by('id')
        .values_list('text', flat=True)
    ) == [
        'upgraded their pack to level 2 with 10 leather from their pack. It now holds 150.',
        'upgraded their pack to level 3 with 20 leather from their pack. It now holds 200.',
    ]


def test_an_upgrade_can_be_paid_from_the_warehouse(country_game):
    game = country_game
    seed_goods(game, inventory={'leather': 12}, personal={'leather': 3})
    with freeze_time(game['start']):
        state = act(game, 'upgrade_pack', source='tribe', level=2)
    assert state['viewer']['pack_level'] == 2
    assert state['viewer']['inventory']['leather'] == 3
    assert own(state)['inventory']['leather'] == 2
    assert Activity.objects.filter(
        tournament=game['tournament'],
        text='upgraded their pack to level 2 with 10 leather from the warehouse. It now holds 150.',
    ).exists()


def test_an_upgrade_that_cannot_be_paid_takes_nothing_and_says_what_is_missing(country_game):
    game = country_game
    seed_goods(game, inventory={'leather': 9}, personal={'leather': 4})
    with freeze_time(game['start']):
        # The whole price comes from one place: the pack's leather and the warehouse's are never added together
        with pytest.raises(ValidationError, match='takes 10 leather. Your pack is 6 leather short.'):
            act(game, 'upgrade_pack', source='personal')
        with pytest.raises(ValidationError, match='takes 10 leather. The warehouse is 1 leather short.'):
            act(game, 'upgrade_pack', source='tribe')
        with pytest.raises(ValidationError):
            act(game, 'upgrade_pack', source='market')
        state = services.get_state(game['alice'], game['tournament'].pk)
    assert state['viewer']['pack_level'] == 1
    assert state['viewer']['inventory']['leather'] == 4
    assert own(state)['inventory']['leather'] == 9


def test_an_upgrade_never_buys_a_level_the_player_did_not_ask_for(country_game):
    game = country_game
    seed_goods(game, personal={'leather': 90})
    with freeze_time(game['start']):
        act(game, 'upgrade_pack', level=2)
        # The same button pressed again from a page that still shows level one
        with pytest.raises(ValidationError, match='already at level 2. Nothing was paid.'):
            act(game, 'upgrade_pack', level=2)
        with pytest.raises(ValidationError, match='already at level 2. Nothing was paid.'):
            act(game, 'upgrade_pack', level=4)
        with pytest.raises(ValidationError):
            act(game, 'upgrade_pack', level=MAX_PACK_LEVEL + 1)
        assert services.get_state(game['alice'], game['tournament'].pk)['viewer']['inventory']['leather'] == 80


def test_a_pack_stops_growing_at_the_highest_level(country_game):
    game = country_game
    seed_goods(game, inventory={'leather': 500})
    with freeze_time(game['start']):
        for level in range(2, MAX_PACK_LEVEL + 1):
            state = act(game, 'upgrade_pack', source='tribe', level=level)
        assert state['viewer']['pack_level'] == MAX_PACK_LEVEL
        assert state['viewer']['storage']['capacity'] == pack_capacity(MAX_PACK_LEVEL) == 300
        # Ten leather for each level the pack had: 10 + 20 + 30 + 40
        assert own(state)['inventory']['leather'] == 400
        with pytest.raises(ValidationError, match='level 5, the highest there is'):
            act(game, 'upgrade_pack', source='tribe')
        assert own(services.get_state(game['alice'], game['tournament'].pk))['inventory']['leather'] == 400


def test_a_bigger_pack_keeps_gathering_and_takes_more_from_the_stores(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'timber')
    # 90 of the 100 spaces are taken once the leather is spent, and two hours bring in 20 timber
    seed_goods(game, inventory={'iron_ore': 80}, personal={'leather': 10, 'stone': 90})
    with freeze_time(game['start']):
        act(game, 'upgrade_pack', level=2)
        gather = act(game, 'queue_job', kind='gather', item='timber', hours=2, plot_id=plot['id'])['jobs'][-1]
    with freeze_time(game['start'] + timedelta(hours=2)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        job = next(row for row in state['jobs'] if row['id'] == gather['id'])
        # At level one the gather would have stopped after an hour with a full pack
        assert (job['status'], job.get('stopped'), job['completed']) == ('completed', None, 20)
        assert state['viewer']['storage'] == {'used': 110, 'capacity': 150}
        # 40 spaces are left, and not one more
        with pytest.raises(ValidationError, match='no room'):
            act(game, 'transfer_items', item='iron_ore', quantity=41, source='tribe', destination='personal')
        state = act(game, 'transfer_items', item='iron_ore', quantity=40, source='tribe', destination='personal')
        assert state['viewer']['storage'] == {'used': 150, 'capacity': 150}


def test_each_citizen_has_their_own_pack_level(country_game):
    game = country_game
    carol = add_citizen(game, 'carol')
    seed_goods(game, inventory={'leather': 10, 'timber': 400})
    with freeze_time(game['start']):
        state = act(game, 'upgrade_pack', user=carol, source='tribe', level=2)
        assert state['viewer']['pack_level'] == 2
        assert state['viewer']['storage'] == {'used': 0, 'capacity': 150}
        # The warehouse paid for carol's pack alone: a fellow citizen's pack is as it was
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert state['viewer']['pack_level'] == 1
        assert state['viewer']['storage'] == {'used': 0, 'capacity': 100}
        take = {'item': 'timber', 'source': 'tribe', 'destination': 'personal'}
        # Each takes from the warehouse what their own pack has room for
        assert act(game, 'transfer_items', user=carol, quantity=150, **take)['viewer']['storage']['used'] == 150
        with pytest.raises(ValidationError, match='no room'):
            act(game, 'transfer_items', quantity=101, **take)
        assert act(game, 'transfer_items', quantity=100, **take)['viewer']['storage']['used'] == 100
    assert player(game, carol)['pack_level'] == 2
    assert 'pack_level' not in player(game)


def test_a_pack_cannot_be_upgraded_without_a_country_or_before_kickoff(tribes_game):
    game = tribes_game
    from .test_integrity import action

    # Before kickoff nothing is made or spent
    response = action(game['alice'], game['tournament'], 'upgrade_pack', expected=400)
    assert 'open at kickoff' in str(response)
