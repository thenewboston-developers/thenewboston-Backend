from datetime import timedelta

import pytest
from django.utils import timezone
from freezegun import freeze_time

from thenewboston.tribes.rules import BUILDINGS, FACILITIES

from .test_integrity import action, snapshot

pytestmark = pytest.mark.django_db(transaction=True)


def prepare(game, owner='alice', terrain=None, extra_plots=1):
    """Stocks the tribe's warehouse and hands it more land. Returns its plots, the home plot first."""
    tournament = game['tournament']
    tournament.refresh_from_db()
    state = tournament.state
    tribe = next(t for t in state['tribes'] if t['id'] == game[f'{owner}_tribe'])
    tribe['inventory'] = {'timber': 500, 'stone': 500}
    home = next(p for p in state['plots'] if p['tribe_id'] == tribe['id'])
    free = [p for p in state['plots'] if p['tribe_id'] is None and (terrain is None or p['terrain'] == terrain)]
    # The nearest free plots, so the land stays in one piece like land bought in the game
    free.sort(key=lambda p: (max(abs(p['x'] - home['x']), abs(p['y'] - home['y'])), p['id']))
    for plot in free[:extra_plots]:
        plot['tribe_id'] = tribe['id']
    tournament.save(update_fields=['state'])
    return [home, *free[:extra_plots]]


def warehouse(game, state, owner='alice'):
    return next(t for t in state['tribes'] if t['id'] == game[f'{owner}_tribe'])['inventory']


def test_the_buildings_that_serve_a_whole_tribe_are_the_furnace_and_the_workshop():
    assert FACILITIES == ['furnace', 'workshop']
    assert all(BUILDINGS[building]['resource'] for building in BUILDINGS if building not in FACILITIES)


@pytest.mark.parametrize('facility', FACILITIES)
def test_a_tribe_builds_one_of_each_facility_wherever_it_stands(active_game, facility):
    game = active_game
    alice, tournament = game['alice'], game['tournament']
    home, other = prepare(game)
    name = facility.replace('_', ' ')
    now = timezone.now()

    with freeze_time(now):
        state = action(alice, tournament, 'queue', kind='build', item=facility, plot_id=home['id'])
        job = state['jobs'][-1]
        stock = dict(warehouse(game, state))

        # While one is on its way, a second is refused on every plot and takes no materials
        for plot in (home, other):
            refused = action(alice, tournament, 'queue', kind='build', item=facility, plot_id=plot['id'], expected=400)
            assert refused[0]['message'] == (
                f'A {name} is already being built for your tribe. One serves every member.'
            )
        assert warehouse(game, snapshot(alice, tournament)) == stock

        # Giving up on it frees the tribe to build it elsewhere
        action(alice, tournament, 'cancel_job', job_id=job['id'])
        action(alice, tournament, 'queue', kind='build', item=facility, plot_id=other['id'])

    with freeze_time(now + timedelta(hours=1, seconds=1)):
        state = snapshot(alice, tournament)
        assert facility in next(p for p in state['plots'] if p['id'] == other['id'])['buildings']
        stock = dict(warehouse(game, state))
        for plot in (home, other):
            refused = action(alice, tournament, 'queue', kind='build', item=facility, plot_id=plot['id'], expected=400)
            assert refused[0]['message'] == (
                f'Your tribe already has a {name}. One serves every member, from any plot.'
            )
        assert warehouse(game, snapshot(alice, tournament)) == stock

        # The other facility is a different building, and another tribe has its own
        twin = next(entry for entry in FACILITIES if entry != facility)
        action(alice, tournament, 'queue', kind='build', item=twin, plot_id=home['id'])
        rival_home = prepare(game, owner='bob', extra_plots=0)[0]
        action(game['bob'], tournament, 'queue', kind='build', item=facility, plot_id=rival_home['id'])


def test_a_teammates_facility_under_construction_counts_for_the_tribe(active_game):
    game = active_game
    alice, tournament = game['alice'], game['tournament']
    home, other = prepare(game)
    tournament.refresh_from_db()
    start = timezone.now()
    tournament.state['jobs'].append(
        {
            'id': tournament.state['next_id'],
            'user_id': 0,
            'tribe_id': game['alice_tribe'],
            'kind': 'build',
            'item': 'furnace',
            'quantity': 1,
            'completed': 0,
            'plot_id': other['id'],
            'start_at': (start + timedelta(hours=2)).isoformat(),
            'end_at': (start + timedelta(hours=3)).isoformat(),
            'status': 'queued',
            'source': 'tribe',
            'destination': 'tribe',
            'inputs': {},
            'target_id': None,
        }
    )
    tournament.state['next_id'] += 1
    tournament.save(update_fields=['state'])

    refused = action(alice, tournament, 'queue', kind='build', item='furnace', plot_id=home['id'], expected=400)
    assert refused[0]['message'] == 'A furnace is already being built for your tribe. One serves every member.'


def test_gathering_buildings_stay_one_to_a_plot_and_every_plot_can_have_its_own(active_game):
    game = active_game
    alice, tournament = game['alice'], game['tournament']
    _, first, second = prepare(game, terrain='forest', extra_plots=2)

    action(alice, tournament, 'queue', kind='build', item='lumber_camp', plot_id=first['id'])
    refused = action(alice, tournament, 'queue', kind='build', item='lumber_camp', plot_id=first['id'], expected=400)
    assert refused[0]['message'] == 'This building already exists or is queued on this plot.'
    state = action(alice, tournament, 'queue', kind='build', item='lumber_camp', plot_id=second['id'])

    camps = [job for job in state['jobs'] if job['item'] == 'lumber_camp' and job['status'] != 'cancelled']
    assert sorted(job['plot_id'] for job in camps) == sorted([first['id'], second['id']])


def test_a_project_asks_for_a_facility_once_and_only_while_the_tribe_has_none(active_game):
    game = active_game
    alice, tournament = game['alice'], game['tournament']
    home = prepare(game, extra_plots=0)[0]
    project = {'title': 'Raise the furnace', 'item': 'furnace'}

    refused = action(alice, tournament, 'create_work_order', quantity=2, expected=400, **project)
    assert refused[0]['message'] == 'A tribe has one furnace, so ask for 1.'
    state = action(alice, tournament, 'create_work_order', quantity=1, **project)
    assert state['work_orders'][-1]['quantity'] == 1

    # Buildings that improve a plot can still be asked for in any number
    action(alice, tournament, 'create_work_order', title='Camps', item='lumber_camp', quantity=3)

    tournament.refresh_from_db()
    next(p for p in tournament.state['plots'] if p['id'] == home['id'])['buildings'].append('furnace')
    tournament.save(update_fields=['state'])
    refused = action(alice, tournament, 'create_work_order', quantity=1, expected=400, **project)
    assert refused[0]['message'] == 'Your tribe already has a furnace. One serves every member.'
