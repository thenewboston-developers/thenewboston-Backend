"""Gathering comparisons describe the actual default deposit without consuming it."""

from copy import deepcopy
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from freezegun import freeze_time

from thenewboston.tribes import services, world
from thenewboston.tribes.models import PlotState

from .test_country_economy import act, add_citizen, fresh, land, seed_goods


def deposit(game, monkeypatch, *, item='timber', remaining=10, renewable=False, regrowth=0):
    """Give the first two veins different supplies, making the default choice observable."""
    tournament = fresh(game)
    plot = land(game)
    original_layout = world.layout

    def selected_layout(current, selected_plot):
        tiles, veins = original_layout(current, selected_plot)
        if selected_plot['id'] != plot['id']:
            return tiles, veins
        veins = {key: dict(value) for key, value in veins.items()}
        for key, capacity, richness in [('0:0', 100, 1), ('1:0', 1000, 20)]:
            veins[key].update(
                resource=item, capacity=capacity, richness=richness, renewable=renewable, regrowth=regrowth
            )
        return tiles, veins

    monkeypatch.setattr(world, 'layout', selected_layout)
    row, _ = PlotState.objects.get_or_create(tournament=tournament, plot_id=plot['id'])
    row.deposits['0:0'] = remaining
    row.save()
    return plot


def summary(game, plot, item='timber', *, now=None, user=None):
    tournament = fresh(game)
    user = user or game['alice']
    tribe = services._tribe(tournament.state, user.pk)
    return services._gathering(tournament, tribe, user.pk, now or game['start'])[plot['id']][item]


def test_depleted_default_vein_matches_queued_work_even_when_a_richer_vein_exists(country_game, monkeypatch):
    game = country_game
    plot = deposit(game, monkeypatch, remaining=0)
    before = summary(game, plot)
    assert before == {'remaining': 0, 'renewable': False, 'workers': 0, 'buildings': 0, 'estimated_hour_yield': 0}
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'])
    queued = fresh(game).state['jobs'][-1]
    assert queued['vein_id'] == '0:0'
    # The richer second vein is not silently substituted in either the preview or actual work.
    with freeze_time(game['start'] + timedelta(hours=1)):
        state = services.get_state(game['alice'], game['tournament'].pk)
    assert state['viewer']['inventory'].get('timber', 0) == 0


@pytest.mark.parametrize(('renewable', 'expected'), [(False, 5), (True, 6)])
def test_estimate_shares_finite_supply_and_regrowth_with_other_gatherers(
    country_game, monkeypatch, renewable, expected
):
    game = country_game
    citizen = add_citizen(game, 'preview_worker')
    plot = deposit(game, monkeypatch, remaining=10, renewable=renewable, regrowth=2)
    with freeze_time(game['start']):
        act(game, 'queue_job', user=citizen, kind='gather', item='timber', hours=1, plot_id=plot['id'])
    result = summary(game, plot)
    assert result['workers'] == 1
    assert result['estimated_hour_yield'] == expected
    # With conditions unchanged the independent real gathering path agrees with the forecast.
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'])
    with freeze_time(game['start'] + timedelta(hours=1)):
        state = services.get_state(game['alice'], game['tournament'].pk)
    assert state['viewer']['inventory']['timber'] == expected


def test_estimate_releases_a_competitors_demand_when_their_pack_fills(country_game, monkeypatch):
    game = country_game
    citizen = add_citizen(game, 'nearly_full_worker')
    plot = deposit(game, monkeypatch, remaining=10)
    tournament = fresh(game)
    tournament.state['players'][str(citizen.pk)]['inventory'] = {'stone': 99}
    tournament.save(update_fields=['state'])
    with freeze_time(game['start']):
        act(game, 'queue_job', user=citizen, kind='gather', item='timber', hours=1, plot_id=plot['id'])
    assert summary(game, plot)['estimated_hour_yield'] == 9


def test_estimate_releases_a_competitors_demand_when_their_job_ends(country_game, monkeypatch):
    game = country_game
    citizen = add_citizen(game, 'short_gather_worker')
    plot = deposit(game, monkeypatch, remaining=0, renewable=True, regrowth=2)
    with freeze_time(game['start']):
        act(game, 'queue_job', user=citizen, kind='gather', item='timber', quantity=5, plot_id=plot['id'])
        # This later job is deliberately not forecast: the comparison concerns current activity.
        act(game, 'queue_job', user=citizen, kind='gather', item='timber', hours=1, plot_id=plot['id'])
    result = summary(game, plot)
    assert result['workers'] == 1
    # Share regrowth for half an hour (0.5), then have it alone for half an hour (1).
    assert result['estimated_hour_yield'] == 1.5


def test_building_competition_uses_room_and_ignores_full_or_unfinished_buildings(country_game, monkeypatch):
    game = country_game
    plot = deposit(game, monkeypatch, remaining=10)
    row = PlotState.objects.get(tournament=game['tournament'], plot_id=plot['id'])
    for index, (stored, status) in enumerate([(99, 'ready'), (100, 'ready'), (0, 'constructing')]):
        entity = services._entity(game['tournament'].state, 'lumber_camp', 0, 0, status=status)
        entity.update(id=10000 + index, stored=stored)
        row.buildings.append(entity)
    row.save()
    monkeypatch.setattr(
        world, 'deposit_for', lambda current, selected, entity: world.layout(current, selected)[1]['0:0']
    )
    result = summary(game, plot)
    assert result['buildings'] == 1
    assert result['estimated_hour_yield'] == 9


@pytest.mark.parametrize(
    ('item', 'personal', 'hungry', 'expected'),
    [
        ('timber', {}, False, 10),
        ('timber', {'axe': 1}, False, 20),
        ('stone', {'pickaxe': 1}, False, 20),
        ('timber', {'axe': 1}, True, 10),
        ('wheat', {}, True, 10),
        ('timber', {'stone': 97}, False, 3),
        ('timber', {'stone': 100}, False, 0),
    ],
)
def test_viewer_estimate_uses_current_tools_hunger_and_pack_space(
    country_game, monkeypatch, item, personal, hungry, expected
):
    game = country_game
    plot = deposit(game, monkeypatch, item=item, remaining=100)
    seed_goods(game, personal=personal)
    tournament = fresh(game)
    tournament.state['tribes'][0]['hungry'] = hungry
    tournament.save(update_fields=['state'])
    assert summary(game, plot, item)['estimated_hour_yield'] == expected


def test_viewers_existing_work_is_not_counted_twice_and_queued_workers_are_omitted(country_game, monkeypatch):
    game = country_game
    citizen = add_citizen(game, 'queued_preview_worker')
    plot = deposit(game, monkeypatch, remaining=10)
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'])
        act(game, 'queue_job', user=citizen, kind='gather', item='timber', hours=1, plot_id=plot['id'])
    tournament = fresh(game)
    other_job = next(job for job in tournament.state['jobs'] if job['user_id'] == citizen.pk)
    other_job.update(
        start_at=(game['start'] + timedelta(hours=1)).isoformat(),
        end_at=(game['start'] + timedelta(hours=2)).isoformat(),
        status='queued',
    )
    tournament.save(update_fields=['state'])
    result = summary(game, plot)
    assert result['workers'] == 0
    assert result['estimated_hour_yield'] == 10


def test_forecasts_keep_fractional_yield_and_stop_at_the_tournament_deadline(country_game, monkeypatch):
    game = country_game
    plot = deposit(game, monkeypatch, remaining=0, renewable=True, regrowth=1)
    tournament = fresh(game)
    tournament.ends_at = game['start'] + timedelta(minutes=30)
    tournament.save(update_fields=['ends_at'])
    assert summary(game, plot)['estimated_hour_yield'] == 0.5
    assert summary(game, plot, now=tournament.ends_at)['estimated_hour_yield'] == 0
    for status in ('upcoming', 'finished'):
        tournament.status = status
        tournament.save(update_fields=['status'])
        assert summary(game, plot)['estimated_hour_yield'] == 0


def test_serialized_comparisons_are_private_and_create_no_plot_rows_or_other_writes(country_game):
    game = country_game
    tournament = fresh(game)
    before = deepcopy(tournament.state)
    plots = list(PlotState.objects.filter(tournament=tournament).values())
    with freeze_time(game['start']), CaptureQueriesContext(connection) as queries:
        state = services._serialize(tournament, game['alice'])
    assert not any(query['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')) for query in queries)
    assert tournament.state == before
    assert list(PlotState.objects.filter(tournament=tournament).values()) == plots
    own = [plot for plot in state['plots'] if plot['tribe_id'] == 1]
    assert own and all(set(plot['gathering']) == set(plot['resources']) for plot in own)
    assert all('gathering' not in plot for plot in state['plots'] if plot['tribe_id'] != 1)
    with freeze_time(game['start']):
        public = services._serialize(tournament, None)
        rival = services._serialize(tournament, game['bob'])
    assert all('gathering' not in plot for plot in public['plots'])
    assert all('gathering' not in plot for plot in rival['plots'] if plot['tribe_id'] != 2)
