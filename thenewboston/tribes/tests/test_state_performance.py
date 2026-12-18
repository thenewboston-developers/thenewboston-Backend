"""Repeated state reads reuse only the public map and deterministic terrain."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from freezegun import freeze_time

from thenewboston.tribes import services, world
from thenewboston.tribes.models import PlotState
from thenewboston.tribes.rules import work_seconds

from .test_integrity import client_for


def read(client, tournament, **params):
    response = client.get('/api/tribes/state', {'tournament_id': tournament.pk, **params})
    assert response.status_code == 200
    return response.json()


def test_versioned_reads_match_full_state_and_never_reuse_private_previews(active_game):
    game = active_game
    tournament = game['tournament']
    with freeze_time(tournament.starts_at):
        initial = read(game['alice'], tournament, map_version='initial')
        version = initial['map_version']
        plots = initial['plots']
        assert plots and all('gathering' not in plot for plot in plots)
        for client in (game['alice'], game['bob'], client_for()):
            full = read(client, tournament)
            current = read(client, tournament, map_version=version)
            assert 'plots' not in current
            assert current.pop('map_version') == version
            previews = current.pop('gathering')
            if full['viewer'] is None:
                assert previews == {}
            else:
                assert previews.keys() == {
                    str(plot['id']) for plot in plots if plot['tribe_id'] == full['viewer']['tribe_id']
                }
            current['plots'] = [
                {**plot, 'gathering': previews[str(plot['id'])]} if str(plot['id']) in previews else plot
                for plot in plots
            ]
            assert current == full


def test_map_version_changes_only_for_public_changes(active_game):
    game = active_game
    tournament = game['tournament']
    client = game['alice']
    with freeze_time(tournament.starts_at):
        first = read(client, tournament, map_version='initial')
        plot_id, resources = next(iter(first['gathering'].items()))
        item = next(iter(resources))
        row, _ = PlotState.objects.get_or_create(tournament=tournament, plot_id=int(plot_id))
        row.supplies[item] = 1
        row.save()
        version = first['map_version']
        updated = read(client, tournament, map_version=version)
        assert 'plots' not in updated
        assert updated['gathering'][plot_id][item]['remaining'] == 1
        row.buildings.append(services._entity(tournament.state, 'barricade', 0, 0, status='ready'))
        row.save()
        changed = read(client, tournament, map_version=version)
        assert changed['map_version'] != version
        assert 'barricade' in next(plot for plot in changed['plots'] if plot['id'] == int(plot_id))['buildings']
        assert changed['plots'] == read(client_for(), tournament, map_version='initial')['plots']


def test_snapshot_reads_wallet_balances_once_and_does_not_edit_stored_jobs(active_game):
    game = active_game
    tournament = game['tournament']
    user = game['alice_wallet'].owner
    job = {
        'kind': 'build',
        'item': 'barricade',
        'user_id': user.pk,
        'tribe_id': game['alice_tribe'],
        'source': 'personal',
        'status': 'completed',
        'reserved': {'lumber': 5},
    }
    tournament.state['jobs'] = [{**job, 'id': i} for i in range(services.RECENT_JOBS + 5)]
    before = deepcopy(tournament.state)
    with CaptureQueriesContext(connection) as queries:
        snapshot = services._state_snapshot(tournament, user, None)
    assert sum('FROM "wallets_wallet"' in q['sql'] for q in queries) == 1
    assert snapshot['viewer']['wallet_balance'] == game['alice_wallet'].balance
    assert snapshot['jobs'][0]['id'] == 5
    assert all('reserved' not in shown for shown in snapshot['jobs'])
    assert tournament.state == before


def test_unit_recovery_looks_up_each_countrys_workshop_once(active_game):
    tournament = active_game['tournament']
    for level, tribe in enumerate(tournament.state['tribes'], 1):
        row = PlotState.objects.get(tournament=tournament, plot_id=tribe['capital_id'])
        row.buildings.append({**services._entity(tournament.state, 'workshop', 0, 0, status='ready'), 'level': level})
        for x in (3, 6, 9):
            row.buildings.append(
                {**services._entity(tournament.state, 'catapult', x, 0, status='ready'), 'armed': False}
            )
        row.save()
    with patch.object(services, '_site', wraps=services._site) as lookup:
        snapshot = services._state_snapshot(tournament, None, None)
    assert lookup.call_count == 2
    assert len(snapshot['units']) == 6
    for level, tribe in enumerate(tournament.state['tribes'], 1):
        units = [unit for unit in snapshot['units'] if unit['tribe_id'] == tribe['id']]
        assert {unit['rearm']['seconds'] for unit in units} == {work_seconds('catapult', level) // 2}


@pytest.mark.django_db
def test_layout_reuse_depends_on_every_terrain_input():
    def layout(seed='state-cache-test', geography=2, **changes):
        game = SimpleNamespace(state={'world_seed': seed, 'resource_geography': geography})
        return world.layout(game, {'id': 1, 'country_code': 'US', 'terrain': 'land', **changes})

    first = layout()
    assert layout(tribe_id=2) is first
    assert layout(seed='different-world') is not first
    assert layout(geography=1) is not first
    assert layout(country_code='IN') is not first
    assert layout(terrain='sea') is not first
    assert layout(id=2) is not first
