from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from thenewboston.checkers.models import CheckersMatch
from thenewboston.game_rewards.models import GameRewardDecision
from thenewboston.general.models import GuestGameSession
from thenewboston.product_analytics.models import AnalyticsEvent

BASE = '/api/checkers/matches'
pytestmark = pytest.mark.django_db


def guest_match(client, token, *, quick=True, finish=True):
    client.credentials(HTTP_X_GUEST_TOKEN=token, HTTP_X_POSTHOG_DISTINCT_ID=str(uuid4()))
    payload = {
        'request_id': str(uuid4()),
        'mode': 'computer',
        'difficulty': 'easy',
        'quick_play': quick,
        'time_limit_seconds': 300,
    }
    response = client.post(BASE, payload, format='json')
    assert response.status_code == 201, response.data
    match = response.data
    if finish:
        path = f'{BASE}/{match["id"]}'
        for _ in range(2 if quick else 1):
            data = {'expected_version': match['version']}
            if quick:
                data['path'] = match['legal_moves'][0]
            response = client.post(path + ('/move' if quick else '/resign'), data, format='json')
            assert response.status_code == 200, response.data
            match = response.data
        assert match['status'] == 'finished'
    return match['id']


def test_save_is_private_idempotent_and_preserves_guest_funnel(settings, bucky, dmitry):
    settings.POSTHOG_ENABLED = True
    client = APIClient()
    token = client.post('/api/guest-games/session').data['token']
    other_id = guest_match(client, token, finish=False)
    pk = guest_match(client, token)
    path = f'{BASE}/{pk}'
    save = path + '/save-result'
    assert client.post(save).status_code in (401, 403)
    client.force_authenticate(bucky)
    assert client.get(path).status_code == 404
    for _ in range(2):
        response = client.post(save)
        assert response.status_code == 200
        assert response.data['white']['id'] == bucky.pk
        assert response.data['your_side'] == 'white'
        assert response.data['guest_session_id'] is None
        assert response.data['computer_reward'] is None
        assert response.data['winner'] == 'white'
    assert [row['id'] for row in client.get(BASE + '?mine=1').data['results']] == [pk]
    assert not GameRewardDecision.objects.exists()
    events = AnalyticsEvent.objects.filter(properties__match_key=f'checkers:{pk}').order_by('occurred_at')
    assert [e.event for e in events] == ['game_started', 'game_engaged', 'game_completed']
    assert len({e.distinct_id for e in events}) == 1
    assert all(e.properties['auth_state'] == 'guest' and e.properties['quick_play'] for e in events)
    client.force_authenticate(dmitry)
    assert client.post(save).status_code == 404
    assert client.get(path).status_code == 404
    client.force_authenticate(None)
    client.credentials(HTTP_X_GUEST_TOKEN=token)
    assert client.get(path).status_code == 404
    assert client.get(f'{BASE}/{other_id}').status_code == 200


@pytest.mark.parametrize('case', ['active', 'ordinary', 'expired', 'missing', 'forged', 'another'])
def test_save_only_accepts_the_finished_quick_games_own_capability(case, bucky):
    client = APIClient()
    session = client.post('/api/guest-games/session').data
    pk = guest_match(client, session['token'], quick=case != 'ordinary', finish=case != 'active')
    if case == 'another':
        client.credentials(HTTP_X_GUEST_TOKEN=client.post('/api/guest-games/session').data['token'])
    if case == 'missing':
        client.credentials()
    if case == 'forged':
        client.credentials(HTTP_X_GUEST_TOKEN=str(session['session_id']))
    if case == 'expired':
        GuestGameSession.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    client.force_authenticate(bucky)
    assert client.post(f'{BASE}/{pk}/save-result').status_code == 404
    assert CheckersMatch.objects.get(pk=pk).guest_session_id == session['session_id']
