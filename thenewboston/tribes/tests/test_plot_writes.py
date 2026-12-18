"""Catching a tournament up writes back only the plots that changed, in one statement.

Every page load catches the tournament up. Writing every stored plot back, changed or not, cost one query per plot on
each request (Sentry reported it as an N+1 on the state, plot, tournaments and actions endpoints and the sweep).
"""

from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from freezegun import freeze_time

from thenewboston.tribes import services, world
from thenewboston.tribes.models import PlotState

from .test_country_economy import act, fresh, resource_plot


def plot_writes(game, at):
    """The statements that wrote plots while a citizen loaded the game at `at`."""
    with freeze_time(at), CaptureQueriesContext(connection) as queries:
        services.get_state(game['alice'], game['tournament'].pk)
    return [query['sql'] for query in queries.captured_queries if query['sql'].startswith('UPDATE "tribes_plotstate"')]


def stored(game):
    return {
        row.plot_id: (row.supplies, row.buildings) for row in PlotState.objects.filter(tournament=game['tournament'])
    }


def test_loading_the_game_writes_only_the_plots_that_changed_in_one_statement(country_game):
    game = country_game
    tournament = fresh(game)
    # A played tournament has a stored row for every plot that has been worked or built on
    for plot in tournament.state['plots']:
        if plot['tribe_id']:
            world.contents(tournament, plot['id'])
    plot, _ = resource_plot(game, 'stone')
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='stone', hours=1, plot_id=plot['id'])
    before = stored(game)

    # Nothing has had time to change
    assert plot_writes(game, game['start']) == []
    assert stored(game) == before

    # Half an hour of gathering draws on the stone of one plot
    later = game['start'] + timedelta(minutes=30)
    [write] = plot_writes(game, later)
    after = stored(game)
    changed = {plot_id for plot_id in after if after[plot_id] != before[plot_id]}
    assert plot['id'] in changed
    assert len(changed) < len(after)
    assert after[plot['id']][0]['stone'] < world.supply(fresh(game), plot, 'stone')['capacity']
    written = PlotState.objects.filter(tournament=game['tournament'], updated_at=later)
    assert set(written.values_list('plot_id', flat=True)) == changed

    # Catching up a second time at the same moment finds nothing new to write
    assert plot_writes(game, later) == []


def test_an_action_writes_what_it_changed_after_catching_up(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'stone')
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='stone', hours=1, plot_id=plot['id'])
    with freeze_time(game['start'] + timedelta(minutes=30)):
        act(game, 'queue_job', kind='gather', item='stone', hours=1, plot_id=plot['id'])
    # What the first gather took by the time the second was queued is in the database, not only in memory
    left = PlotState.objects.get(tournament=game['tournament'], plot_id=plot['id']).supplies['stone']
    assert left < world.supply(fresh(game), plot, 'stone')['capacity']


def test_rival_plot_read_advances_production_once_without_disclosing_supplies(country_game):
    game = country_game
    tournament = game['tournament']
    plot, _ = resource_plot(game, 'stone')
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='stone', hours=1, plot_id=plot['id'])
    with freeze_time(game['start'] + timedelta(minutes=30)), CaptureQueriesContext(connection) as queries:
        rival = services.get_plot(game['bob'], tournament.pk, plot['id'])
        owner = services.get_plot(game['alice'], tournament.pk, plot['id'])
    writes = [q for q in queries.captured_queries if q['sql'].startswith('UPDATE "tribes_plotstate"')]
    assert len(writes) == 1
    assert rival['supplies'] is rival['hauling'] is None
    assert rival['tiles'] == owner['tiles']
    stone = next(s for s in owner['supplies'] if s['resource'] == 'stone')
    row = PlotState.objects.get(tournament=tournament, plot_id=plot['id'])
    assert stone['remaining'] == row.supplies['stone'] == stone['capacity'] - 5


def test_plot_batch_preserves_distinct_contents_and_skips_unchanged_rows(country_game):
    tournament = fresh(country_game)
    first, second, untouched = [services._plot_row(tournament, i) for i in (1, 2, 3)]
    first.supplies = {'stone': 17.25}
    second.supplies = {'clay': 13}
    second.buildings = [{'id': 42, 'order': {'item': "miner's tools", 'active': True}}]
    now = country_game['start'] + timedelta(minutes=2)
    with freeze_time(now), CaptureQueriesContext(connection) as queries:
        services._save_world(tournament)
        services._save_world(tournament)
    [write] = queries.captured_queries
    assert write['sql'].startswith('UPDATE "tribes_plotstate"')
    assert 'CASE' not in write['sql']
    saved = PlotState.objects.in_bulk([first.pk, second.pk, untouched.pk])
    for row in (first, second):
        assert saved[row.pk].supplies == row.supplies
        assert saved[row.pk].buildings == row.buildings
        assert saved[row.pk].updated_at == row.updated_at == now
    assert saved[untouched.pk].updated_at == untouched.updated_at

    # The saved snapshot must still detect changes inside nested JSON.
    second.buildings[0]['order']['active'] = False
    services._save_world(tournament)
    assert PlotState.objects.get(pk=second.pk).buildings == second.buildings
