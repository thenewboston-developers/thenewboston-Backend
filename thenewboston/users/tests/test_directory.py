from unittest.mock import Mock
from uuid import uuid4

import pytest
from model_bakery import baker
from redis import RedisError

from thenewboston.general.clients.redis import get_redis_client
from thenewboston.users import presence
from thenewboston.users.models import User

pytestmark = pytest.mark.django_db
URL = '/api/users/directory'


@pytest.fixture(autouse=True)
def isolated_presence(monkeypatch):
    # Redis is shared by the local server and parallel test workers.
    monkeypatch.setattr(presence, 'CONNECTIONS_KEY', f'test:presence:{uuid4()}')
    yield
    get_redis_client().delete(presence.CONNECTIONS_KEY)


def test_public_directory_ranks_all_active_accounts_before_pagination(api_client, django_assert_num_queries):
    baker.make(User, username='Amy')
    baker.make(User, username='amy')
    inactive = baker.make(User, username='gone', is_active=False)
    zoe = baker.make(User, username='Zoe')
    rob = baker.make(User, username='rob', avatar='images/avatar.png', is_staff=True, bio='Hello')
    for user in (zoe, rob, inactive):
        presence.heartbeat(f'{user.pk}:socket')

    # Request savepoints and three queries for total count, page and active online count.
    with django_assert_num_queries(5):
        response = api_client.get(URL, {'limit': 2})

    assert response.status_code == 200
    assert response.data['count'] == 4
    assert response.data['online_count'] == 2
    assert response.data['previous'] is None
    assert response.data['results'] == [
        {'id': rob.pk, 'username': 'rob', 'is_online': True, 'avatar': rob.avatar.url, 'avatar_thumbnail': None},
        {'id': zoe.pk, 'username': 'Zoe', 'is_online': True, 'avatar': None, 'avatar_thumbnail': None},
    ]

    second = api_client.get(response.data['next'])
    assert second.data['next'] is None
    assert second.data['previous']
    assert second.data['online_count'] == 2
    assert [user['username'] for user in second.data['results']] == ['Amy', 'amy']
    assert not any(user['is_online'] for user in second.data['results'])


def test_directory_can_leave_out_everyone_who_is_offline(authenticated_api_client):
    baker.make(User, username='offline')
    inactive = baker.make(User, username='gone', is_active=False)
    zoe = baker.make(User, username='Zoe')
    for user in (zoe, inactive):
        presence.heartbeat(f'{user.pk}:socket')

    response = authenticated_api_client.get(URL, {'online': 'true'})

    assert [user['username'] for user in response.data['results']] == ['bucky', 'Zoe']
    assert response.data['count'] == response.data['online_count'] == 2
    assert response.data['next'] is None


def test_directory_bounds_results_and_counts_the_signed_in_viewer_before_socket_opens(authenticated_api_client):
    baker.make(User, _quantity=100, _bulk_create=True)

    default = authenticated_api_client.get(URL)
    assert default.data['count'] == 101
    assert default.data['online_count'] == 1
    assert len(default.data['results']) == 50
    assert default.data['results'][0]['id'] == authenticated_api_client.forced_user.pk
    assert default.data['results'][0]['is_online'] is True
    assert all(user['is_online'] is False for user in default.data['results'][1:])
    assert not presence.online_user_ids()  # The request itself leaves no global presence behind.

    capped = authenticated_api_client.get(URL, {'limit': 999})
    assert len(capped.data['results']) == 100
    assert capped.data['next']


def test_presence_is_shared_by_workers_and_expires_per_connection(monkeypatch):
    now = 1000
    monkeypatch.setattr(presence, 'time', lambda: now)
    presence.heartbeat('1:closed')
    presence.heartbeat('1:open')
    presence.heartbeat('2:lost')

    # A separate connection pool sees the same shared state.
    monkeypatch.setattr(presence, '_client', get_redis_client)
    presence.disconnect('1:closed')
    assert presence.online_user_ids() == {1, 2}
    now += 45
    presence.heartbeat('1:open')
    now = 1000 + presence.TIMEOUT_SECONDS
    assert presence.online_user_ids() == {1}
    presence.disconnect('1:open')
    assert not presence.online_user_ids()

    presence.heartbeat('3:open')
    redis = get_redis_client()
    assert redis.zcard(presence.CONNECTIONS_KEY) == 1
    assert 0 < redis.ttl(presence.CONNECTIONS_KEY) <= presence.TIMEOUT_SECONDS


def test_directory_still_lists_accounts_when_presence_is_unavailable(api_client, bucky, monkeypatch):
    monkeypatch.setattr(presence, '_client', Mock(side_effect=RedisError))
    response = api_client.get(URL)

    assert response.status_code == 200
    assert response.data['online_count'] == 0
    assert response.data['results'] == [
        {'id': bucky.pk, 'username': 'bucky', 'avatar': None, 'avatar_thumbnail': None, 'is_online': False}
    ]
    assert api_client.get(URL, {'online': 'true'}).data['results'] == []
