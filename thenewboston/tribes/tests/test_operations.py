from datetime import timedelta

import pytest
from django.conf import settings
from django.utils import timezone

from thenewboston.tribes.models import TribesControl
from thenewboston.tribes.tasks import sweep_tribes

pytestmark = pytest.mark.django_db(transaction=True)


def test_plot_route_returns_generated_tiles_and_tells_only_the_holder_about_deposits(tribes_game):
    tournament = tribes_game['tournament']
    plot = next(plot for plot in tournament.state['plots'] if plot['tribe_id'] == tribes_game['alice_tribe'])
    response = tribes_game['alice'].get(f'/api/tribes/plots/{plot["id"]}', {'tournament_id': tournament.pk})
    assert response.status_code == 200
    assert response.data['plot']['id'] == plot['id']
    assert response.data['tile_size'] == 16
    assert len(response.data['tiles']) == 256
    # A tile says what its ground is and never which deposit lies under it
    assert all(set(tile) == {'x', 'y', 'terrain'} for tile in response.data['tiles'])
    assert len(response.data['deposits']) == 16
    other = next(plot for plot in tournament.state['plots'] if plot['tribe_id'] != tribes_game['alice_tribe'])
    response = tribes_game['alice'].get(f'/api/tribes/plots/{other["id"]}', {'tournament_id': tournament.pk})
    assert response.data['deposits'] is None


def test_worker_task_advances_only_enabled_tribes(tribes_game):
    tournament = tribes_game['tournament']
    tournament.starts_at = timezone.now() - timedelta(seconds=1)
    tournament.save(update_fields=['starts_at'])
    result = sweep_tribes.apply(throw=True).get()
    assert tournament.pk in result['processed']
    tournament.refresh_from_db()
    assert tournament.status == 'active'
    before = tournament.state
    schedule = dict(settings.CELERY_BEAT_SCHEDULE)
    TribesControl.objects.filter(pk=1).update(writes_enabled=False, processing_enabled=False)
    assert sweep_tribes.apply(throw=True).get() == 0
    tournament.refresh_from_db()
    assert tournament.state == before
    assert settings.CELERY_BEAT_SCHEDULE == schedule
    assert any(entry['task'] != 'tasks.sweep_tribes' for entry in schedule.values())


def test_closed_gate_does_not_serialize_obsolete_state(tribes_game):
    tournament = tribes_game['tournament']
    tournament.state = {'tribes': [{'founder_id': 1}], 'plots': []}
    tournament.save(update_fields=['state'])
    TribesControl.objects.filter(pk=1).update(
        writes_enabled=False, processing_enabled=False, transition_completed=False
    )
    client = tribes_game['alice']
    assert client.get('/api/tribes/state', {'tournament_id': tournament.pk}).status_code == 503
    assert client.get('/api/tribes/plots/1', {'tournament_id': tournament.pk}).status_code == 503
    assert client.get('/api/tribes/catalog').status_code == 200
