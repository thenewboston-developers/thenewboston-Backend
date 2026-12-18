"""A player's Tribes record on their profile: the tournaments they entered, their country there and how it ranks."""

import re
from collections import Counter
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from thenewboston.tribes import career, services
from thenewboston.tribes.profile import player_record

from .test_integrity import client_for

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def fresh_cache():
    cache.clear()
    yield
    cache.clear()


def games(user_id, client=None):
    response = (client or client_for()).get(f'/api/user/{user_id}/games')
    assert response.status_code == 200, response.data
    return response.data['tribes']


def land_attack(game, damage):
    """Alice's country lands an attack on Bob's, written as the war log keeps a landed attack."""
    tournament = game['tournament']
    tournament.refresh_from_db()
    tournament.state.setdefault('attacks', []).append(
        {
            'id': len(tournament.state.get('attacks', [])) + 1,
            'attacker_id': game['alice_tribe'],
            'target_tribe_id': game['bob_tribe'],
            'target_id': 0,
            'status': 'landed',
            'result': {'sent': damage + 5, 'stopped': 5, 'landed': damage},
        }
    )
    tournament.save(update_fields=['state'])


def level(game):
    """Have Bob's country control as many plots as Alice's, so that territory places neither above the other."""
    tournament = game['tournament']
    tournament.refresh_from_db()
    held = Counter(plot['tribe_id'] for plot in tournament.state['plots'])
    short = held[game['alice_tribe']] - held[game['bob_tribe']]
    assert short > 0
    for plot in [p for p in tournament.state['plots'] if p['tribe_id'] is None][:short]:
        plot['tribe_id'] = game['bob_tribe']
    tournament.save(update_fields=['state'])
    services.advance_tournament(tournament.pk)


def finish(game):
    tournament = game['tournament']
    tournament.refresh_from_db()
    tournament.ends_at = timezone.now() - timedelta(seconds=1)
    tournament.save(update_fields=['ends_at'])
    tournament = services.advance_tournament(tournament.pk)
    assert tournament.status == 'finished'
    return tournament


def test_a_tournament_that_has_not_started_names_the_country_without_a_standing(tribes_game):
    game = tribes_game
    alice, tournament = game['alice_wallet'].owner, game['tournament']
    record = games(alice.pk)
    assert record['summary'] == {'entered': 1, 'finished': 0, 'best': None, 'awards': 0}
    (row,) = record['tournaments']
    assert (row['id'], row['title'], row['status']) == (tournament.pk, tournament.title, 'upcoming')
    assert (row['starts_at'], row['ends_at']) == (tournament.starts_at.isoformat(), tournament.ends_at.isoformat())
    assert row['cover_image'] is None
    assert row['country'] == {
        'id': game['alice_tribe'],
        'name': 'United States',
        'country_code': 'US',
        'emblem_image': None,
        'citizens': 1,
        'is_leader': True,
    }
    assert row['standing'] is None
    assert row['awards'] == []


def test_a_running_tournament_shows_where_the_country_stands_now(active_game):
    game = active_game
    alice, bob = game['alice_wallet'].owner, game['bob_wallet'].owner
    # Nobody has attacked. Alice's country controls more territory, which places it first
    assert games(alice.pk)['tournaments'][0]['standing'] == {'rank': 1, 'score': 0, 'countries': 2, 'tied': False}
    assert games(bob.pk)['tournaments'][0]['standing'] == {'rank': 2, 'score': 0, 'countries': 2, 'tied': False}
    # Level on territory too, and with nothing produced by either, the two countries share first place
    level(game)
    assert games(alice.pk)['tournaments'][0]['standing'] == {'rank': 1, 'score': 0, 'countries': 2, 'tied': True}
    land_attack(game, 30)
    assert games(alice.pk)['tournaments'][0]['standing'] == {'rank': 1, 'score': 30, 'countries': 2, 'tied': False}
    row = games(bob.pk)['tournaments'][0]
    assert row['standing'] == {'rank': 2, 'score': -30, 'countries': 2, 'tied': False}
    assert row['country']['name'] == 'India'
    # What a citizen has made is not told while the tournament is played
    assert row['awards'] == []
    assert games(bob.pk)['summary'] == {'entered': 1, 'finished': 0, 'best': None, 'awards': 0}


def test_a_finished_tournament_keeps_the_final_place_and_names_the_awards_won(active_game):
    game = active_game
    alice, bob = game['alice_wallet'].owner, game['bob_wallet'].owner
    land_attack(game, 12)
    tournament = game['tournament']
    tournament.refresh_from_db()
    tournament.state['players'][str(alice.pk)]['production'] = {'timber': 40, 'bread': 3}
    tournament.state['players'][str(bob.pk)]['production'] = {'timber': 40}
    tournament.save(update_fields=['state'])
    finish(game)
    record = games(alice.pk)
    (row,) = record['tournaments']
    assert row['status'] == 'finished'
    assert row['standing'] == {'rank': 1, 'score': 12, 'countries': 2, 'tied': False}
    # The most gathered is shared with Bob; nobody else crafted anything
    assert row['awards'] == ['gatherer', 'crafter']
    assert record['summary'] == {'entered': 1, 'finished': 1, 'best': {'rank': 1, 'tied': False}, 'awards': 2}
    record = games(bob.pk)
    assert record['tournaments'][0]['standing'] == {'rank': 2, 'score': -12, 'countries': 2, 'tied': False}
    assert record['tournaments'][0]['awards'] == ['gatherer']
    assert record['summary'] == {'entered': 1, 'finished': 1, 'best': {'rank': 2, 'tied': False}, 'awards': 1}


def test_the_best_place_prefers_one_held_alone_and_tournaments_are_listed_newest_first(active_game):
    game = active_game
    alice = game['alice_wallet'].owner
    # The first tournament ends with its two countries level in everything, so they share first place
    level(game)
    finish(game)
    # A second tournament, which starts later, that Alice's country wins outright
    later = services.create_tournament(
        title='Later', starts_at=timezone.now() + timedelta(days=1), max_players=4, actor=game['admin']
    )
    services.add_participant(later.pk, alice.pk, actor=game['admin'])
    later = services.create_country(later.pk, country_code='DE', actor=game['admin'])
    germany = later.state['tribes'][-1]['id']
    later = services.create_country(later.pk, country_code='BR', actor=game['admin'])
    brazil = later.state['tribes'][-1]['id']
    later = services.assign_participant(later.pk, alice.pk, germany, actor=game['admin'])
    later.status = 'finished'
    later.state['battle'] = {
        'standings': [
            {'tribe_id': germany, 'rank': 1, 'score': 9},
            {'tribe_id': brazil, 'rank': 2, 'score': -9},
        ],
        'attacks': [],
    }
    later.save(update_fields=['state', 'status'])
    record = games(alice.pk)
    assert [row['title'] for row in record['tournaments']] == ['Later', 'Test tournament']
    assert [row['standing']['tied'] for row in record['tournaments']] == [False, True]
    assert record['tournaments'][0]['country']['is_leader'] is False
    assert record['summary'] == {'entered': 2, 'finished': 2, 'best': {'rank': 1, 'tied': False}, 'awards': 0}


def test_a_player_without_a_country_is_listed_without_one(tribes_game):
    game = tribes_game
    newcomer = baker.make('users.User', username='newcomer')
    services.add_participant(game['tournament'].pk, newcomer.pk, actor=game['admin'])
    (row,) = games(newcomer.pk)['tournaments']
    assert (row['country'], row['standing'], row['awards']) == (None, None, [])
    tournament = game['tournament']
    tournament.refresh_from_db()
    tournament.starts_at = timezone.now() - timedelta(hours=1)
    tournament.save(update_fields=['starts_at'])
    assert services.advance_tournament(tournament.pk).status == 'active'
    (row,) = games(newcomer.pk)['tournaments']
    assert (row['status'], row['country'], row['standing']) == ('active', None, None)
    finish(game)
    record = games(newcomer.pk)
    assert (record['tournaments'][0]['country'], record['tournaments'][0]['standing']) == (None, None)
    assert record['summary'] == {'entered': 1, 'finished': 1, 'best': None, 'awards': 0}


def test_the_record_is_public_and_leaves_out_other_players_and_retired_tournaments(active_game):
    game = active_game
    alice, tournament = game['alice_wallet'].owner, game['tournament']
    stranger = baker.make('users.User', username='stranger')
    empty = {
        'tournaments': [],
        'summary': {'entered': 0, 'finished': 0, 'best': None, 'awards': 0},
        'career': career.summary(stranger.pk),
    }
    assert empty['career']['level']['level'] == 1 and not any(empty['career']['totals'].values())
    assert games(stranger.pk) == empty
    # Signed in or not, anyone reads the same record
    assert games(alice.pk, client_for(stranger)) == games(alice.pk)
    assert client_for().get(f'/api/user/{stranger.pk + 1000}/games').status_code == 404
    tournament.refresh_from_db()
    tournament.gameplay_retired_at = timezone.now()
    tournament.state = {}
    tournament.save(update_fields=['gameplay_retired_at', 'state'])
    assert games(alice.pk) == empty


def test_the_record_reads_one_row_for_each_tournament_and_counts_awards_once(active_game):
    game = active_game
    alice = game['alice_wallet'].owner
    finish(game)
    with CaptureQueriesContext(connection) as cold:
        first = player_record(alice.pk)
    with CaptureQueriesContext(connection) as warm:
        second = player_record(alice.pk)
    assert first == second
    # The tournaments in one query and the career in another, and the awards of a finished one only the first time
    assert (len(cold), len(warm)) == (3, 2)
    # The tournament's whole world is never read, only the parts named
    assert not re.search(r'"state"(?! (->|#>))', warm[0]['sql'])
