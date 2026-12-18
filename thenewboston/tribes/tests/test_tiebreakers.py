"""What places countries that are level on score.

With no attack landed, every country used to finish level on first place, whether it played or not. Countries level on
score are now placed by the land they claimed since kickoff, and countries level on that by the goods they produced.
"""

from datetime import timedelta

import pytest
from django.utils.dateparse import parse_datetime
from freezegun import freeze_time

from thenewboston.tribes import services
from thenewboston.tribes.models import PlotState
from thenewboston.tribes.rules import distance

from .test_country_economy import act, fresh, land, resource_plot, seed_goods, site
from .test_places import own
from .test_production_layout import stand

pytestmark = pytest.mark.django_db(transaction=True)


def view(game, *, user=None, at=None):
    with freeze_time(at or game['start']):
        return services.get_state(user or game['alice'], game['tournament'].pk)


def places(state):
    return {row['tribe_id']: (row['rank'], row['decided_by']) for row in state['standings']}


def claim(game, *, at=None):
    """Have the United States claim a plot next to its land, and answer when the claim is settled."""
    with freeze_time(at or game['start']):
        act(game, 'treasury_deposit', amount=100)
        seed_goods(game, inventory={'lumber': 20, 'stone': 20, 'bread': 10})
        tournament = fresh(game)
        homes = [p for p in tournament.state['plots'] if p['tribe_id'] == 1]
        target = next(
            p for p in tournament.state['plots'] if p['tribe_id'] is None and any(distance(p, h) == 1 for h in homes)
        )
        job = act(game, 'purchase_land', plot_id=target['id'])['jobs'][-1]
    return parse_datetime(job['end_at'])


def test_countries_that_did_nothing_share_first_place(country_game):
    state = view(country_game)
    assert [(own(state, i)['claimed'], own(state, i)['produced']) for i in (1, 2)] == [(0, 0), (0, 0)]
    assert places(state) == {1: (1, 'tied'), 2: (1, 'tied')}
    assert [(row['territory'], row['production']) for row in state['standings']] == [(0, 0), (0, 0)]


def test_a_country_that_claims_land_stands_above_one_that_does_not(country_game):
    game = country_game
    settled = claim(game)
    # A claim that is still being settled is not the country's land yet
    assert places(view(game)) == {1: (1, 'tied'), 2: (1, 'tied')}
    state = view(game, at=settled)
    assert (own(state)['claimed'], own(state, 2)['claimed']) == (1, 0)
    assert places(state) == {1: (1, 'territory'), 2: (2, 'territory')}
    assert state['standings'][0]['territory'] == 1
    # Every player sees the same order
    assert places(view(game, user=game['bob'], at=settled)) == places(state)
    # The land a country began with is not counted: only what it holds beyond it
    tournament = fresh(game)
    for tribe in tournament.state['tribes']:
        held = [p for p in tournament.state['plots'] if p['tribe_id'] == tribe['id']]
        assert tribe['claimed'] == sum(p['country_code'] != tribe['country_code'] for p in held)


def test_goods_count_however_a_country_makes_them(country_game):
    game = country_game
    plot, spot = resource_plot(game, 'timber')
    with freeze_time(game['start']):
        # By hand: ten an hour, without an axe
        act(game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'])
    state = view(game, at=game['start'] + timedelta(hours=1))
    gathered = state['viewer']['production']['timber']
    assert gathered > 0 and own(state)['produced'] == gathered
    # Crafted: each finished good counts as one, whatever went into it
    seed_goods(game, inventory={'timber': 20})
    with freeze_time(game['start'] + timedelta(hours=1)):
        act(game, 'queue_job', kind='craft', item='lumber', quantity=5, source='tribe')
    state = view(game, at=game['start'] + timedelta(hours=2))
    assert own(state)['produced'] == gathered + 5
    # By a production building, which nobody has to work
    camp = stand(game, plot, 'lumber_camp', spot['x'], spot['y'])
    before = own(view(game, at=game['start'] + timedelta(hours=2)))['produced']
    state = view(game, at=game['start'] + timedelta(hours=4))
    stored = next(row for row in own(state)['output'] if row['id'] == camp)['stored']
    assert stored > 0 and own(state)['produced'] == before + stored
    # By a furnace left to keep making one of its goods
    tournament = fresh(game)
    home = land(game)
    x, y = site(
        tournament, home, 'furnace', PlotState.objects.filter(tournament=tournament, plot_id=home['id']).first()
    )
    furnace = stand(game, home, 'furnace', x, y)
    seed_goods(game, inventory={'iron_ore': 100, 'coal': 50})
    with freeze_time(game['start'] + timedelta(hours=4)):
        before = own(act(game, 'set_order', plot_id=home['id'], building_id=furnace, item='iron_ingot', keep=3))
    state = view(game, at=game['start'] + timedelta(hours=5))
    made = own(state)['orders'][0]['made']
    grown = next(row for row in own(state)['output'] if row['id'] == camp)['stored'] - stored
    assert made == 3 and own(state)['produced'] == before['produced'] + made + grown
    # A country that only produced stands above one that did nothing, and India made nothing
    assert own(state, 2)['produced'] == 0
    assert places(state) == {1: (1, 'production'), 2: (2, 'production')}


def test_land_decides_before_goods(country_game):
    game = country_game
    settled = claim(game)
    with freeze_time(game['start']):
        act(game, 'queue_job', user=game['bob'], kind='gather', item='wheat', hours=1, plot_id=india_land(game)['id'])
    state = view(game, at=max(settled, game['start'] + timedelta(hours=1)))
    assert own(state, 2)['produced'] > own(state)['produced'] == 0
    # India produced more, but the United States claimed land
    assert places(state) == {1: (1, 'territory'), 2: (2, 'territory')}


def india_land(game):
    return next(p for p in fresh(game).state['plots'] if p['tribe_id'] == 2 and p['terrain'] == 'land')


def test_the_final_standings_keep_the_order_and_what_decided_it(country_game):
    game = country_game
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='wheat', hours=1, plot_id=land(game)['id'])
    state = view(game, at=game['tournament'].ends_at)
    assert state['tournament']['status'] == 'finished'
    final = state['battle']['standings']
    assert [(row['tribe_id'], row['rank'], row['score'], row['decided_by']) for row in final] == [
        (1, 1, 0, 'production'),
        (2, 2, 0, 'production'),
    ]
    assert final[0]['production'] == state['viewer']['production']['wheat'] > 0
    assert state['standings'] == final


def test_a_tournament_under_way_starts_from_what_it_already_kept(country_game):
    game = country_game
    tournament = fresh(game)
    home = land(game)
    x, y = site(
        tournament, home, 'furnace', PlotState.objects.filter(tournament=tournament, plot_id=home['id']).first()
    )
    order = {'item': 'iron_ingot', 'keep': 0, 'made': 7, 'reserved': {}, 'progress': 0, 'user_id': game['alice'].pk}
    stand(game, home, 'furnace', x, y, order=order)
    tournament = fresh(game)
    homes = [p for p in tournament.state['plots'] if p['tribe_id'] == 1]
    for plot in [p for p in tournament.state['plots'] if p['tribe_id'] is None and distance(p, homes[0]) <= 2][:2]:
        plot['tribe_id'] = 1
    for tribe in tournament.state['tribes']:
        del tribe['claimed'], tribe['produced']
    # What a citizen built is not goods, and only goods are counted
    tournament.state['players'][str(game['alice'].pk)]['production'] = {'timber': 40, 'lumber': 5, 'lumber_camp': 2}
    tournament.save(update_fields=['state'])
    state = view(game, at=game['start'] + timedelta(seconds=1))
    assert (own(state)['claimed'], own(state)['produced']) == (2, 52)
    assert (own(state, 2)['claimed'], own(state, 2)['produced']) == (0, 0)
    assert places(state) == {1: (1, 'territory'), 2: (2, 'territory')}
    # It is counted once: looking again adds nothing
    again = view(game, at=game['start'] + timedelta(seconds=2))
    assert (own(again)['claimed'], own(again)['produced']) == (2, 52)
