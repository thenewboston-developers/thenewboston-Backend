"""Read costs stay bounded as the directory and forge history grow."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from thenewboston.hearthfront import alliances, crafting
from thenewboston.hearthfront.alliance_models import Alliance, CraftProject
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db


@pytest.fixture
def viewer():
    return create_player('WorkshopReader', 'Less!Waiting!At!Forges!217')


def project(alliance, creator, **fields):
    return CraftProject(
        alliance=alliance,
        created_by=creator,
        recipe_id='rage-brew',
        output_definition_id='rage-brew',
        ingredients={'herbs': 2, 'essence': 1},
        required_balance=200,
        duration_seconds=300,
        **fields,
    )


def test_directory_100_alliances_uses_same_query_count_as_one(viewer):
    first = Alliance.objects.create(name='First forge', name_key='first forge')
    alliances.overview(viewer)  # Create the singleton lock outside the measurement.
    with CaptureQueriesContext(connection) as small:
        result = alliances.overview(viewer)
    assert len(result['alliances']) == 1
    Alliance.objects.bulk_create([Alliance(name=f'Other forge {i}', name_key=f'other forge {i}') for i in range(99)])
    # Looking through the directory must not settle every other player's forge.
    queued = project(first, viewer, updated_at=timezone.now() - timedelta(hours=1))
    queued.save()
    with CaptureQueriesContext(connection) as large:
        result = alliances.overview(viewer)
    assert len(result['alliances']) == 100
    assert len(large) == len(small)
    assert len(large) <= 7
    queued.refresh_from_db()
    assert queued.progress_seconds == 0


def test_forge_serialization_has_constant_queries_and_keeps_active_queue(viewer):
    forge = Alliance.objects.create(name='Large queue', name_key='large queue', state='ready', bank_coins=3000)
    CraftProject.objects.bulk_create([project(forge, viewer) for _ in range(100)])
    now = timezone.now()
    CraftProject.objects.bulk_create(
        [project(forge, viewer, status='completed', completed_at=now - timedelta(seconds=i)) for i in range(120)]
    )
    with CaptureQueriesContext(connection) as queries:
        projects = crafting.projects_json(forge)
    assert len(queries) == 2
    active = [value for value in projects if value['status'] == 'active']
    completed = [value for value in projects if value['status'] == 'completed']
    assert len(active) == 100 and len(completed) == 100
    assert [value['paused_reason'] for value in active[:3]] == [None, None, None]
    assert all('forge slot' in value['paused_reason'] for value in active[3:])
    assert all(value['paused_reason'] is None for value in completed)


def test_directory_settles_due_peace_without_backdating_work(viewer):
    now = timezone.now()
    forge = Alliance.objects.create(
        name='Peace boundary',
        name_key='peace boundary',
        state='ready',
        bank_coins=200,
        peace_at=now - timedelta(seconds=20),
    )
    queued = project(forge, viewer, created_at=now - timedelta(seconds=50), updated_at=now - timedelta(seconds=50))
    queued.save()
    with patch('django.utils.timezone.now', return_value=now):
        result = alliances.overview(viewer)
    row = next(value for value in result['alliances'] if value['id'] == str(forge.pk))
    queued.refresh_from_db()
    assert row['state'] == 'peaceful'
    assert queued.progress_seconds == pytest.approx(30)


def test_worker_skips_idle_alliances_but_finishes_active_projects(viewer):
    Alliance.objects.bulk_create([Alliance(name=f'Quiet forge {i}', name_key=f'quiet forge {i}') for i in range(100)])
    forge = Alliance.objects.create(name='Working forge', name_key='working forge', state='ready', bank_coins=200)
    queued = project(forge, viewer, updated_at=timezone.now() - timedelta(seconds=301))
    queued.save()
    with patch('thenewboston.hearthfront.alliances.advance_alliance', wraps=alliances.advance_alliance) as advance:
        crafting.tick_alliances()
    assert advance.call_count == 1
    forge.refresh_from_db()
    queued.refresh_from_db()
    assert forge.items == {'rage-brew': 1}
    assert queued.status == 'completed'
