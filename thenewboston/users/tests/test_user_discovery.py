import pytest
from model_bakery import baker

from thenewboston.users.models import User
from thenewboston.users.views.user_search import UserDiscoveryThrottle

pytestmark = pytest.mark.django_db
URL = '/api/users/discover'


def test_public_discovery_ranks_active_usernames_and_returns_only_profile_summaries(api_client):
    baker.make(User, username='aliceNova')
    baker.make(User, username='NovaZ')
    baker.make(User, username='novaA')
    baker.make(User, username='nova_gone', is_active=False)
    baker.make(User, username='another', email='nova@example.com', first_name='Nova', bio='Nova')
    exact = baker.make(User, username='Nova', avatar='images/nova.png', bio='Hi', is_staff=True)
    legacy = baker.make(User, username='NOVA')

    response = api_client.get(URL, {'q': '  @nOvA  '})

    assert response.status_code == 200
    assert [user['username'] for user in response.data] == ['Nova', 'NOVA', 'novaA', 'NovaZ', 'aliceNova']
    assert response.data[0] == {'id': exact.pk, 'username': 'Nova', 'avatar': exact.avatar.url, 'bio': 'Hi'}
    assert response.data[1] == {'id': legacy.pk, 'username': 'NOVA', 'avatar': None, 'bio': ''}


def test_discovery_limits_results_after_ranking_in_one_query(authenticated_api_client, django_assert_num_queries):
    for number in range(12):
        baker.make(User, username=f'player_{number:02}')
    baker.make(User, username='aarX0')  # The underscore in the query must be literal.
    baker.make(User, username='r_0')

    # One lookup between the two request savepoint statements.
    with django_assert_num_queries(3):
        response = authenticated_api_client.get(URL, {'q': 'r_0', 'page_size': 999})

    assert response.status_code == 200
    assert [user['username'] for user in response.data] == ['r_0', *(f'player_{number:02}' for number in range(9))]


@pytest.mark.parametrize('params', [{}, {'q': ''}, {'q': ' @ '}, {'q': '@x'}, {'q': 'x' * 151}, {'q': 'ab\x00'}])
def test_invalid_queries_return_no_suggestions_without_scanning_users(api_client, django_assert_num_queries, params):
    with django_assert_num_queries(2):  # Request savepoints only.
        response = api_client.get(URL, params)

    assert response.status_code == 200
    assert response.data == []


def test_discovery_throttles_anonymous_clients_separately_from_members(
    api_client, authenticated_api_client, monkeypatch
):
    monkeypatch.setattr(UserDiscoveryThrottle, 'rate', '1/minute')
    monkeypatch.setattr(UserDiscoveryThrottle, 'scope', 'test_user_discovery')

    assert api_client.get(URL, {'q': 'buc'}).status_code == 200
    assert api_client.get(URL, {'q': 'buc'}).status_code == 429
    assert authenticated_api_client.get(URL, {'q': 'buc'}).status_code == 200
