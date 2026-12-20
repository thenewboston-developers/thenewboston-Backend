from unittest.mock import Mock
from uuid import uuid4

import pytest
from model_bakery import baker
from redis import RedisError

from thenewboston.general.clients.redis import get_redis_client
from thenewboston.users import presence

pytestmark = pytest.mark.django_db


def stats_url(user):
    return f'/api/user/{user.pk}/stats'


@pytest.fixture(autouse=True)
def isolated_presence(monkeypatch):
    # Redis is shared by the local server and parallel test workers.
    monkeypatch.setattr(presence, 'CONNECTIONS_KEY', f'test:presence:{uuid4()}')
    yield
    get_redis_client().delete(presence.CONNECTIONS_KEY)


def test_visitor_reads_everything_the_top_of_a_profile_shows(api_client, bucky, dmitry, bucky_tnb_wallet):
    baker.make('social.Follower', follower=dmitry, following=bucky)
    baker.make('social.Post', owner=bucky, _quantity=2)
    # What another member sent is shown on the profile, but it is not a post the member wrote
    baker.make('social.Post', owner=dmitry, recipient=bucky)

    response = api_client.get(stats_url(bucky))

    assert response.status_code == 200
    assert response.data == {
        'id': bucky.pk,
        'date_joined': bucky.date_joined.isoformat().replace('+00:00', 'Z'),
        'default_wallet_balance': bucky_tnb_wallet.balance,
        'followers_count': 1,
        'following_count': 0,
        'follows_self': False,
        'is_online': False,
        'posts_count': 2,
        'self_following': False,
    }


def test_a_member_with_nothing_yet_has_zeros(api_client, dmitry):
    # No wallet, and not even the currency the balance is counted in
    response = api_client.get(stats_url(dmitry))

    assert response.status_code == 200
    assert response.data['default_wallet_balance'] == 0
    assert response.data['followers_count'] == 0
    assert response.data['following_count'] == 0
    assert response.data['posts_count'] == 0


def test_the_balance_is_the_one_in_the_default_currency(api_client, bucky, bucky_tnb_wallet, bucky_yyy_wallet):
    bucky_yyy_wallet.balance = 5
    bucky_yyy_wallet.save()

    assert api_client.get(stats_url(bucky)).data['default_wallet_balance'] == bucky_tnb_wallet.balance


def test_each_direction_of_following_is_reported_on_its_own(authenticated_api_client, dmitry):
    viewer = authenticated_api_client.forced_user

    response = authenticated_api_client.get(stats_url(dmitry))
    assert (response.data['self_following'], response.data['follows_self']) == (False, False)

    baker.make('social.Follower', follower=viewer, following=dmitry)
    response = authenticated_api_client.get(stats_url(dmitry))
    assert (response.data['self_following'], response.data['follows_self']) == (True, False)
    assert (response.data['followers_count'], response.data['following_count']) == (1, 0)

    baker.make('social.Follower', follower=dmitry, following=viewer)
    response = authenticated_api_client.get(stats_url(dmitry))
    assert (response.data['self_following'], response.data['follows_self']) == (True, True)
    assert (response.data['followers_count'], response.data['following_count']) == (1, 1)


def test_other_members_following_each_other_says_nothing_about_the_viewer(authenticated_api_client, dmitry):
    carl = baker.make('users.User', username='carl')
    baker.make('social.Follower', follower=carl, following=dmitry)
    baker.make('social.Follower', follower=dmitry, following=carl)

    response = authenticated_api_client.get(stats_url(dmitry))

    assert (response.data['self_following'], response.data['follows_self']) == (False, False)


def test_a_member_is_online_while_one_of_their_sockets_is_connected(api_client, bucky, dmitry):
    presence.heartbeat(f'{dmitry.pk}:socket')

    assert api_client.get(stats_url(dmitry)).data['is_online'] is True
    assert api_client.get(stats_url(bucky)).data['is_online'] is False

    presence.disconnect(f'{dmitry.pk}:socket')
    assert api_client.get(stats_url(dmitry)).data['is_online'] is False


def test_own_profile_is_online_before_the_socket_connects(authenticated_api_client, dmitry):
    viewer = authenticated_api_client.forced_user

    assert authenticated_api_client.get(stats_url(viewer)).data['is_online'] is True
    # Looking at a profile does not put its member online
    assert authenticated_api_client.get(stats_url(dmitry)).data['is_online'] is False
    assert not presence.online_user_ids()


def test_a_deactivated_member_is_never_online(api_client):
    gone = baker.make('users.User', username='gone', is_active=False)
    presence.heartbeat(f'{gone.pk}:socket')

    assert api_client.get(stats_url(gone)).data['is_online'] is False


def test_the_profile_still_loads_when_presence_is_unavailable(api_client, bucky, monkeypatch):
    monkeypatch.setattr(presence, '_client', Mock(side_effect=RedisError))

    response = api_client.get(stats_url(bucky))

    assert response.status_code == 200
    assert response.data['is_online'] is False


def test_one_query_reads_the_profile_however_much_the_member_has(
    api_client, authenticated_api_client, bucky_tnb_wallet, django_assert_num_queries
):
    bucky = authenticated_api_client.forced_user
    members = baker.make('users.User', _quantity=5)
    for member in members:
        baker.make('social.Follower', follower=member, following=bucky)
        baker.make('social.Follower', follower=bucky, following=member)
    baker.make('social.Post', owner=bucky, _quantity=7)

    for client in (api_client, authenticated_api_client):
        # The request's savepoint, the read and the savepoint's release
        with django_assert_num_queries(3) as queries:
            response = client.get(stats_url(bucky))

        assert [query['sql'].split()[0] for query in queries] == ['SAVEPOINT', 'SELECT', 'RELEASE']
        assert (response.data['followers_count'], response.data['following_count']) == (5, 5)
        assert response.data['posts_count'] == 7


def test_an_unknown_member_is_not_found(api_client):
    assert api_client.get('/api/user/999999/stats').status_code == 404
