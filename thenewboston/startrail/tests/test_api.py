from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from django.core.cache import cache
from django.db import close_old_connections
from freezegun import freeze_time
from model_bakery import baker
from rest_framework.test import APIClient

from thenewboston.startrail.models import StartrailResult
from thenewboston.startrail.rules import BoardRandom, _solution, daily_seed, make_board, score_route
from thenewboston.startrail.services import save_result
from thenewboston.startrail.views import ReadThrottle, ResultThrottle

from .test_rules import DAY, FULL_PATH, SHORT_PATH

pytestmark = pytest.mark.django_db
BOARD = '/api/startrail/board'
LEADERBOARD = '/api/startrail/leaderboard'
RESULTS = '/api/startrail/results'


@pytest.fixture(autouse=True)
def fixed_day():
    cache.clear()
    with freeze_time('2026-12-24 14:00:00+00:00'):
        yield
    cache.clear()


def client_for(user=None):
    client = APIClient()
    if user:
        client.force_authenticate(user)
    return client


def submit(client, path=FULL_PATH, day=DAY, **extra):
    return client.post(RESULTS, {'date': day.isoformat(), 'rules_version': 1, 'path': path, **extra}, format='json')


def test_guest_can_load_daily_practice_and_leaderboard_without_creating_accounts():
    client = client_for()
    response = client.get(BOARD)
    assert response.status_code == 200
    assert response.data == {
        **make_board(daily_seed(DAY)),
        'id': 'daily-v1-2026-12-24',
        'mode': 'daily',
        'date': '2026-12-24',
        'next_daily_at': '2026-12-25T00:00:00+00:00',
        'personal_best': None,
        'reward': {'amount': 100, 'currency': 'TNB', 'available': False, 'claimed': False, 'can_claim': False},
    }
    assert response['Cache-Control'] == 'private, no-store'
    practice = client.get(BOARD, {'seed': 0})
    assert practice.status_code == 200
    assert practice.data['mode'] == 'practice'
    assert practice.data['date'] is None
    assert practice.data['next_daily_at'] is None
    assert practice.data['personal_best'] is None
    assert client.get(BOARD, {'seed': 4294967295}).status_code == 200
    rankings = client.get(LEADERBOARD)
    assert rankings.status_code == 200
    assert rankings.data == {'date': DAY.isoformat(), 'rules_version': 1, 'entries': [], 'personal_best': None}
    assert submit(client).status_code == 401
    assert StartrailResult.objects.count() == 0


@pytest.mark.parametrize(
    'query',
    [
        '?seed=-1',
        '?seed=4294967296',
        '?seed=1.0',
        '?seed=',
        '?seed=abc',
        '?seed=00000000001',
        '?seed=1&seed=2',
        '?seed=1&date=2026-12-24',
        '?date=2026-12-24&date=2026-12-24',
        '?date=2026-12-25',
        '?date=2025-12-23',
        '?date=2026-02-30',
        '?date=2026-2-3',
        '?date=not-a-date',
        '?date=',
        '?version=2',
    ],
)
def test_board_rejects_malformed_ambiguous_and_unbounded_queries(query):
    assert client_for().get(BOARD + query).status_code == 400


@pytest.mark.parametrize('query', ['?seed=1', '?date=2026-12-25', '?date=2026-12-24&date=2026-12-24', '?date=no'])
def test_leaderboard_rejects_invalid_queries(query):
    assert client_for().get(LEADERBOARD + query).status_code == 400


def test_daily_clock_and_archive_use_utc_and_same_board_for_everyone(bucky):
    guest = client_for()
    member = client_for(bucky)
    assert guest.get(BOARD).data == member.get(BOARD).data
    assert guest.get(BOARD, {'date': '2025-12-24'}).status_code == 200
    with freeze_time('2026-12-25 00:00:01+00:00'):
        board = guest.get(BOARD).data
    assert board['date'] == '2026-12-25'
    assert board['seed'] == 20261225
    assert board['next_daily_at'] == '2026-12-26T00:00:00+00:00'


def test_scores_improve_monotonically_are_idempotent_and_private(bucky, dmitry):
    client = client_for(bucky)
    first = submit(client, SHORT_PATH)
    assert first.status_code == 200
    assert first.data == {
        'result': {'stars': 2, 'moves': 10},
        'personal_best': {'stars': 2, 'moves': 10},
        'improved': True,
        'reward': {'status': 'not_eligible', 'amount': 0, 'currency': 'TNB', 'already_claimed': False},
    }
    assert first['Cache-Control'] == 'private, no-store'
    better = submit(client)
    assert better.status_code == 200
    assert better.data['personal_best'] == {'stars': 8, 'moves': 18}
    assert better.data['improved'] is True
    repeated = submit(client)
    assert repeated.data['improved'] is False
    worse = submit(client, SHORT_PATH)
    assert worse.data['result'] == {'stars': 2, 'moves': 10}
    assert worse.data['personal_best'] == {'stars': 8, 'moves': 18}
    assert worse.data['improved'] is False
    best = StartrailResult.objects.get()
    assert best.path == FULL_PATH
    assert best.user == bucky
    assert client.get(BOARD).data['personal_best'] == {'stars': 8, 'moves': 18}
    assert client_for(dmitry).get(BOARD).data['personal_best'] is None
    assert client_for().get(BOARD).data['personal_best'] is None


@pytest.mark.parametrize(
    'body',
    [
        {'date': DAY.isoformat(), 'rules_version': 2, 'path': FULL_PATH},
        {'date': DAY.isoformat(), 'rules_version': True, 'path': FULL_PATH},
        {'date': DAY.isoformat(), 'rules_version': 1, 'path': [0, 35]},
        {'date': DAY.isoformat(), 'rules_version': 1, 'path': [False, *SHORT_PATH[1:]]},
        {'date': DAY.isoformat(), 'rules_version': 1, 'path': ['0', *SHORT_PATH[1:]]},
        {'date': DAY.isoformat(), 'rules_version': 1, 'path': [0.0, *SHORT_PATH[1:]]},
        {'date': DAY.isoformat(), 'rules_version': 1, 'path': FULL_PATH, 'stars': 999},
        {'date': DAY.isoformat(), 'rules_version': 1, 'path': FULL_PATH, 'user': 999},
        {'date': DAY.isoformat(), 'rules_version': 1, 'path': [0] * 200},
        {'date': DAY.isoformat(), 'rules_version': 1, 'path': None},
        {'rules_version': 1, 'path': FULL_PATH},
        [],
    ],
)
def test_result_cannot_forge_score_user_rules_or_route(bucky, body):
    response = client_for(bucky).post(RESULTS, body, format='json')
    assert response.status_code == 400, response.data
    assert StartrailResult.objects.count() == 0


def test_previous_day_has_midnight_grace_but_future_and_old_scores_are_rejected(bucky):
    client = client_for(bucky)
    yesterday = DAY - timedelta(days=1)
    path = _solution(BoardRandom(daily_seed(yesterday)))
    assert submit(client, path, yesterday).status_code == 200
    assert submit(client, day=DAY - timedelta(days=2)).status_code == 400
    assert submit(client, day=DAY + timedelta(days=1)).status_code == 400
    assert client.post(RESULTS + '?date=2026-12-24', {}).status_code == 400
    assert StartrailResult.objects.count() == 1


def test_rankings_share_ties_and_do_not_expose_routes_or_private_account_fields(bucky, dmitry):
    submit(client_for(bucky))
    submit(client_for(dmitry))
    third = baker.make('users.User', username='third')
    submit(client_for(third), SHORT_PATH)
    response = client_for(bucky).get(LEADERBOARD)
    assert response.status_code == 200
    assert response['Cache-Control'] == 'private, no-store'
    entries = response.data['entries']
    assert [entry['rank'] for entry in entries] == [1, 1, 3]
    assert [entry['stars'] for entry in entries] == [8, 8, 2]
    assert response.data['personal_best'] == {'stars': 8, 'moves': 18}
    assert all(set(entry) == {'rank', 'user', 'stars', 'moves'} for entry in entries)
    assert all(set(entry['user']) == {'id', 'username'} for entry in entries)
    assert client_for().get(LEADERBOARD).data['personal_best'] is None


def test_rankings_are_bounded_and_date_scoped(bucky):
    users = baker.make('users.User', _quantity=25)
    StartrailResult.objects.bulk_create(
        [StartrailResult(user=user, date=DAY, stars=8, moves=18, path=FULL_PATH) for user in users]
    )
    StartrailResult.objects.create(user=bucky, date=DAY - timedelta(days=1), stars=8, moves=18, path=FULL_PATH)
    assert len(client_for().get(LEADERBOARD).data['entries']) == 20
    assert len(client_for().get(LEADERBOARD, {'date': (DAY - timedelta(days=1)).isoformat()}).data['entries']) == 1


def test_same_star_count_prefers_fewer_moves(bucky):
    # Service ordering is independent of the generator and keeps the API's two-field score contract.
    save_result(bucky, DAY, FULL_PATH, {'stars': 2, 'moves': 18})
    answer = save_result(bucky, DAY, SHORT_PATH, {'stars': 2, 'moves': 10})
    assert answer['improved'] is True
    assert answer['personal_best'] == {'stars': 2, 'moves': 10}


def test_reads_are_rate_limited_for_guests_and_members_with_separate_identities(bucky, monkeypatch):
    monkeypatch.setattr(ReadThrottle, 'rate', '2/min')
    for client in (client_for(), client_for(bucky)):
        assert client.get(BOARD).status_code == 200
        assert client.get(LEADERBOARD).status_code == 200
        assert client.get(BOARD).status_code == 429


def test_submissions_have_a_separate_rate_limit_from_reads(bucky, monkeypatch):
    monkeypatch.setattr(ResultThrottle, 'rate', '2/min')
    client = client_for(bucky)
    assert client.get(BOARD).status_code == 200
    assert submit(client).status_code == 200
    assert submit(client).status_code == 200
    response = submit(client)
    assert response.status_code == 429
    assert int(response['Retry-After']) > 0


@pytest.mark.django_db(transaction=True)
def test_concurrent_initial_results_keep_the_best_route():
    user = baker.make('users.User')
    barrier = Barrier(2)

    def write(path):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return save_result(user, DAY, path, score_route(make_board(daily_seed(DAY)), path))
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(write, [SHORT_PATH, FULL_PATH]))
    assert len(results) == 2
    assert StartrailResult.objects.count() == 1
    best = StartrailResult.objects.get()
    assert best.stars == 8
    assert best.moves == 18
    assert best.path == FULL_PATH
