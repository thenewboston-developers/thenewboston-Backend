"""Newly settled plots and goods produced break ties on net damage, independent of starting territory."""

from datetime import timedelta

import pytest
from django.utils.dateparse import parse_datetime
from freezegun import freeze_time

from thenewboston.tribes import services
from thenewboston.tribes.models import CareerEntry, PlotState
from thenewboston.tribes.profile import player_record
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


def held(state, tribe_id=1):
    return sum(plot['tribe_id'] == tribe_id for plot in state['plots'])


def claim(game, *, at=None, tribe_id=1):
    """Claim an adjacent plot and return the time it will settle."""
    user = game['alice'] if tribe_id == 1 else game['bob']
    with freeze_time(at or game['start']):
        act(game, 'treasury_deposit', user=user, amount=100)
        tournament = fresh(game)
        own(tournament.state, tribe_id)['inventory'].update(lumber=20, stone=20, bread=10)
        tournament.save(update_fields=['state'])
        homes = [p for p in tournament.state['plots'] if p['tribe_id'] == tribe_id]
        target = next(
            p for p in tournament.state['plots'] if p['tribe_id'] is None and any(distance(p, h) == 1 for h in homes)
        )
        job = act(game, 'purchase_land', user=user, plot_id=target['id'])['jobs'][-1]
    return parse_datetime(job['end_at'])


def test_unequal_starting_territory_still_shares_first_place(country_game):
    game = country_game
    state = view(game)
    assert (own(state)['territory'], own(state, 2)['territory']) == (held(state), held(state, 2))
    assert held(state) > held(state, 2) > 0
    assert places(state) == {1: (1, 'tied'), 2: (1, 'tied')}
    assert [(row['new_plots'], row['production']) for row in state['standings']] == [(0, 0)] * 2
    assert places(view(game, user=game['bob'])) == places(state)


def test_only_completed_claims_count_for_standings_profiles_and_careers(country_game):
    game = country_game
    before = held(view(game), 2)
    settled = claim(game, tribe_id=2)
    assert places(view(game)) == {1: (1, 'tied'), 2: (1, 'tied')}
    state = view(game, at=settled)
    assert own(state, 2)['territory'] == before + 1 < own(state)['territory']
    assert places(state) == {1: (2, 'new_plots'), 2: (1, 'new_plots')}
    assert [row['new_plots'] for row in state['standings']] == [1, 0]
    assert player_record(game['bob'].pk)['tournaments'][0]['standing']['rank'] == 1
    final = view(game, at=game['tournament'].ends_at)
    assert final['battle']['standings'] == state['standings']
    assert CareerEntry.objects.get(tournament=game['tournament'], user=game['bob']).won


def test_running_game_recovers_prior_settlements_once_and_counts_later_ones(country_game):
    game = country_game
    first = claim(game, tribe_id=2)
    view(game, at=first)
    second = claim(game, tribe_id=2, at=first)
    tournament = fresh(game)
    for tribe in tournament.state['tribes']:
        del tribe['new_plots']
    tournament.save(update_fields=['state'])

    # The profile can be opened before this tournament's first tick under the new rules.
    expected = {'rank': 1, 'score': 0, 'tied': False, 'countries': 2}
    assert player_record(game['bob'].pk)['tournaments'][0]['standing'] == expected
    assert own(view(game, at=first), 2)['new_plots'] == 1
    assert own(view(game, at=second), 2)['new_plots'] == 2
    assert own(view(game, at=second), 2)['new_plots'] == 2
    assert own(fresh(game).state, 2)['new_plots'] == 2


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


def test_new_plots_decide_before_goods(country_game):
    game = country_game
    settled = claim(game)
    with freeze_time(game['start']):
        act(game, 'queue_job', user=game['bob'], kind='gather', item='wheat', hours=1, plot_id=india_land(game)['id'])
    state = view(game, at=settled)
    assert own(state, 2)['produced'] > own(state)['produced'] == 0
    assert places(state) == {1: (1, 'new_plots'), 2: (2, 'new_plots')}


def india_land(game):
    return next(p for p in fresh(game).state['plots'] if p['tribe_id'] == 2 and p['terrain'] == 'land')


def test_the_final_standings_keep_the_order_and_what_decided_it(country_game):
    game = country_game
    with freeze_time(game['start']):
        act(game, 'queue_job', user=game['bob'], kind='gather', item='wheat', hours=1, plot_id=india_land(game)['id'])
    state = view(game, at=game['tournament'].ends_at)
    assert state['tournament']['status'] == 'finished'
    final = state['battle']['standings']
    assert [(row['tribe_id'], row['rank'], row['score'], row['decided_by']) for row in final] == [
        (2, 1, 0, 'production'),
        (1, 2, 0, 'production'),
    ]
    assert final[0]['production'] == own(state, 2)['produced'] > 0
    assert final[0]['new_plots'] == final[1]['new_plots'] == 0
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
    for tribe in tournament.state['tribes']:
        del tribe['territory'], tribe['new_plots'], tribe['produced']
    # What a citizen built is not goods, and only goods are counted
    tournament.state['players'][str(game['alice'].pk)]['production'] = {'timber': 40, 'lumber': 5, 'lumber_camp': 2}
    tournament.save(update_fields=['state'])
    state = view(game, at=game['start'] + timedelta(seconds=1))
    assert (own(state)['territory'], own(state)['produced']) == (held(state), 52)
    assert (own(state, 2)['territory'], own(state, 2)['produced']) == (held(state, 2), 0)
    assert places(state) == {1: (1, 'production'), 2: (2, 'production')}
    # It is counted once: looking again adds nothing
    again = view(game, at=game['start'] + timedelta(seconds=2))
    assert (own(again)['territory'], own(again)['produced']) == (held(state), 52)


def test_a_tournament_that_ended_before_keeps_the_order_it_ended_with(country_game):
    game = country_game
    assert view(game, at=game['tournament'].ends_at)['tournament']['status'] == 'finished'
    tournament = fresh(game)
    # As it was left by the rules of its day: nothing counted for its countries, and score alone on its final table
    for tribe in tournament.state['tribes']:
        del tribe['territory'], tribe['new_plots'], tribe['produced']
    for row in tournament.state['battle']['standings']:
        del row['new_plots'], row['production'], row['decided_by']
        row['rank'] = 1
    tournament.save(update_fields=['state'])
    state = view(game, at=game['tournament'].ends_at + timedelta(days=1))
    assert [(row['tribe_id'], row['rank']) for row in state['standings']] == [(1, 1), (2, 1)]
    assert all(not {'territory', 'new_plots', 'production', 'decided_by'} & set(row) for row in state['standings'])
    # A finished tournament is never advanced again, so nothing is counted for it afterwards
    assert all('produced' not in tribe for tribe in fresh(game).state['tribes'])


def test_finished_tournament_with_attacks_and_territory_tiebreaker_keeps_its_saved_result(country_game):
    game = country_game
    view(game, at=game['tournament'].ends_at)
    tournament = fresh(game)
    assert 'attacks' in tournament.state
    saved = tournament.state['battle']['standings']
    for tribe in tournament.state['tribes']:
        del tribe['new_plots']
    for rank, row in enumerate(saved, 1):
        del row['new_plots']
        row.update(territory=held(tournament.state, row['tribe_id']), decided_by='territory', rank=rank)
    assert saved[0]['territory'] > saved[1]['territory']
    tournament.save(update_fields=['state'])

    state = view(game, at=tournament.ends_at + timedelta(days=1))
    assert state['standings'] == state['battle']['standings'] == saved
    assert player_record(game['bob'].pk)['tournaments'][0]['standing']['rank'] == 2
    assert fresh(game).state['battle']['standings'] == saved
