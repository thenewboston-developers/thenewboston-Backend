"""Public player discovery exposes summaries without leaking owned game state."""

import json
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from thenewboston.hearthfront import profiles, services
from thenewboston.hearthfront.models import Account, Match, Player

pytestmark = pytest.mark.django_db


def player(username, index, balance=0):
    user = get_user_model().objects.create_user(username=username)
    account = Account.objects.create(account_number=f'{index:064x}', balance=balance)
    return Player.objects.create(user=user, account=account, deck=['PRIVATE-DECK'])


def finished(owner, winner, index=0):
    return Match.objects.create(
        player=owner,
        state={
            'winner': winner,
            'round': index + 1,
            'sides': {'player': {'hand': ['SECRET-HAND']}},
            'log': ['SECRET-PLAN'],
        },
        status='finished',
        deadline=timezone.now(),
        finished_at=timezone.now() + timedelta(seconds=index),
        ai_plan={'secret': 'UNREVEALED-PLAN'},
    )


def test_public_profile_ranks_finished_results_without_private_data():
    alice = player('Alice', 1, 123)
    bob = player('Bob', 2)
    newbie = player('Newbie', 3)
    finished(alice, 'player')
    finished(alice, 'opponent')
    finished(alice, 'draw')
    finished(bob, 'player')
    Match.objects.create(player=alice, state={'winner': 'player'}, deadline=timezone.now() + timedelta(minutes=3))
    response = Client().get('/api/hearthfront/profiles/Alice')
    assert response.status_code == 200
    data = response.json()
    assert set(data) == {
        'username',
        'avatar_url',
        'fort_image_url',
        'fort_name',
        'account_number',
        'balance',
        'joined_at',
        'stats',
        'rank',
        'crests',
    }
    assert data['username'] == 'Alice'
    assert data['account_number'] == alice.account_id
    assert data['balance'] == 123
    assert data['stats'] == {'wins': 1, 'losses': 1, 'draws': 1, 'battles': 3, 'win_rate': 33.33}
    assert data['rank'] == 2
    assert data['avatar_url'] is data['fort_image_url'] is None
    assert 'PRIVATE' not in response.content.decode() and 'SECRET' not in response.content.decode()
    blank = profiles.get_profile(newbie.user.username)
    assert blank['stats'] == {'wins': 0, 'losses': 0, 'draws': 0, 'battles': 0, 'win_rate': 0.0}
    assert blank['rank'] == 3
    assert services.me(alice)['avatar_url'] is None


def test_leaderboard_includes_all_new_players_with_stable_ranked_pagination():
    players = [player(f'Keep-{index:02}', index + 1) for index in range(28)]
    finished(players[5], 'player')
    finished(players[5], 'opponent')
    finished(players[6], 'player')
    finished(players[7], 'player')
    finished(players[7], 'player', 1)
    for i in range(3):
        finished(players[7], 'opponent', i + 2)
    client = Client()
    first = client.get('/api/hearthfront/leaderboard').json()
    second = client.get('/api/hearthfront/leaderboard?page=2').json()
    assert (first['count'], first['page'], first['pages']) == (28, 1, 2)
    assert len(first['results']) == 25 and len(second['results']) == 3
    assert [row['username'] for row in first['results'][:3]] == ['Keep-07', 'Keep-06', 'Keep-05']
    assert [row['rank'] for row in first['results'] + second['results']] == list(range(1, 29))
    assert len({row['username'] for row in first['results'] + second['results']}) == 28
    assert profiles.get_profile(second['results'][-1]['username'])['rank'] == 28
    assert client.get('/api/hearthfront/leaderboard?page=3').json()['results'] == []


def test_leaderboard_uses_two_small_queries_without_reading_battle_state(django_assert_num_queries):
    players = [player(f'Keeper{index:02}', index + 1) for index in range(28)]
    for owner in players:
        finished(owner, 'player')
        finished(owner, 'opponent')
    with django_assert_num_queries(2) as queries:
        first = profiles.leaderboard()
    assert first['count'] == 28 and len(first['results']) == 25
    assert first['results'][0]['stats'] == {'wins': 1, 'losses': 1, 'draws': 0, 'battles': 2, 'win_rate': 50.0}
    assert 'hearthfront_match' not in queries.captured_queries[0]['sql']
    assert all('"state"' not in query['sql'] for query in queries.captured_queries)
    with django_assert_num_queries(2):
        second = profiles.leaderboard(2)
    assert len(second['results']) == 3 and second['results'][0]['rank'] == 26
    with django_assert_num_queries(1):
        assert profiles.leaderboard(3)['results'] == []


def test_rankings_follow_database_generated_results_after_state_changes():
    owner = player('Contender', 1)
    match = Match.objects.create(player=owner, state={}, deadline=timezone.now())
    assert match.winner == ''
    Match.objects.filter(pk=match.pk).update(state={'winner': 'player'})
    assert profiles.leaderboard()['results'][0]['stats']['battles'] == 0
    Match.objects.filter(pk=match.pk).update(status='finished')
    assert profiles.leaderboard()['results'][0]['stats']['wins'] == 1
    for winner, key in (('opponent', 'losses'), ('draw', 'draws')):
        Match.objects.filter(pk=match.pk).update(state={'winner': winner})
        stats = profiles.leaderboard()['results'][0]['stats']
        assert stats[key] == 1 and stats['wins'] == 0 and stats['battles'] == 1
    for state in ({}, {'winner': None}):
        Match.objects.filter(pk=match.pk).update(state=state)
        match.refresh_from_db()
        assert match.winner == ''
        assert profiles.leaderboard()['results'][0]['stats'] == {
            'wins': 0,
            'losses': 0,
            'draws': 0,
            'battles': 1,
            'win_rate': 0.0,
        }


def test_prefix_search_is_case_insensitive_bounded_and_lightweight(django_assert_num_queries):
    for index in range(12):
        player(f'Forest{index:02}', index + 1)
    player('Different', 40)
    with django_assert_num_queries(2):
        data = profiles.player_search('FoReSt')
    assert data['count'] == 12 and data['pages'] == 2
    assert len(data['results']) == 10
    assert all(
        row['username'].startswith('Forest') and 'stats' not in row and 'rank' not in row for row in data['results']
    )
    assert len(profiles.player_search('forest', 2)['results']) == 2
    assert profiles.player_search('%')['results'] == []


def test_battle_history_is_finished_only_paginated_and_never_reveals_state():
    owner = player('Historian', 1)
    battles = [finished(owner, ['player', 'opponent', 'draw'][index % 3], index) for index in range(28)]
    active = Match.objects.create(player=owner, state={'round': 30}, deadline=timezone.now() + timedelta(minutes=3))
    client = Client()
    data = client.get('/api/hearthfront/profiles/Historian/battles').json()
    assert (data['count'], data['pages']) == (28, 2)
    assert len(data['results']) == 25
    assert data['results'][0]['id'] == str(battles[-1].id)
    assert data['results'][0]['result'] == 'win'
    assert set(data['results'][0]) == {
        'id',
        'result',
        'round',
        'created_at',
        'finished_at',
        'opponent',
        'chapter_id',
        'stage_number',
    }
    assert data['results'][0]['opponent'] == 'The woodland outpost'
    assert str(active.id) not in json.dumps(data)
    assert 'SECRET' not in json.dumps(data) and 'UNREVEALED' not in json.dumps(data)
    assert len(client.get('/api/hearthfront/profiles/Historian/battles?page=2').json()['results']) == 3
    assert client.get(f'/api/hearthfront/matches/{battles[0].id}').status_code == 401


@pytest.mark.parametrize('page', ['0', '-1', '1.2', 'NaN', '', 'true', '1000001', '9' * 500])
def test_invalid_public_pagination_returns_json_error(page):
    player('Reader', 1)
    client = Client()
    for path in ('leaderboard', 'players', 'profiles/Reader/battles'):
        response = client.get('/api/hearthfront/' + path, {'page': page})
        assert response.status_code == 400
        assert response.json()['error']


def test_unknown_or_invalid_profile_names_fail_cleanly():
    client = Client()
    for ending in ('', '/battles'):
        assert client.get('/api/hearthfront/profiles/unknown' + ending).status_code == 404
        assert client.get('/api/hearthfront/profiles/Bad%00Name' + ending).status_code == 400
    assert client.get('/api/hearthfront/players', {'prefix': 'bad\x00prefix'}).status_code == 400
    assert client.get('/api/hearthfront/players', {'prefix': 'x' * 151}).status_code == 400
    assert client.get('/api/hearthfront/leaderboard').json() == {'results': [], 'count': 0, 'page': 1, 'pages': 1}
