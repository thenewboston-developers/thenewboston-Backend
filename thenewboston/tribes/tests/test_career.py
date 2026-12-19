"""A player's career: what a finished tournament adds to it, the level it gives and the ranking of all players."""

from datetime import timedelta

import pytest
from django.utils import timezone
from model_bakery import baker

from thenewboston.general.enums import NotificationType
from thenewboston.notifications.models import Notification
from thenewboston.tribes import career, services
from thenewboston.tribes.models import CareerEntry, Tournament
from thenewboston.tribes.rules import CRAFTED, RESOURCES

from .test_integrity import client_for, snapshot
from .test_profile import finish, land_attack

pytestmark = pytest.mark.django_db(transaction=True)


def worked(game, user, traded=0, tournament=None, **production):
    """Write down work a player has done, as the tournament keeps it."""
    tournament = tournament or game['tournament']
    tournament.refresh_from_db()
    row = tournament.state['players'].setdefault(
        str(user.pk), {'id': user.pk, 'username': user.username, 'inventory': {}, 'production': {}}
    )
    row['production'].update(production)
    row['traded'] = traded
    country = next(t for t in tournament.state['tribes'] if any(m['id'] == user.pk for m in t['members']))
    country['produced'] += sum(production.get(item, 0) for item in (*RESOURCES, *CRAFTED))
    tournament.save(update_fields=['state'])


def entry_of(game, user):
    return CareerEntry.objects.get(tournament=game['tournament'], user=user)


def people(game):
    return game['alice_wallet'].owner, game['bob_wallet'].owner


def earlier(game, user, **production):
    """A second tournament the player was the only citizen of, which ended a day ago."""
    tournament = services.create_tournament(
        title='Second', starts_at=timezone.now() + timedelta(days=1), max_players=12, actor=game['admin']
    )
    services.add_participant(tournament.pk, user.pk, actor=game['admin'])
    tournament = services.create_country(tournament.pk, country_code='CA', actor=game['admin'])
    tournament = services.assign_participant(
        tournament.pk, user.pk, tournament.state['tribes'][-1]['id'], actor=game['admin']
    )
    if production:
        worked(game, user, tournament=tournament, **production)
    tournament.starts_at = timezone.now() - timedelta(days=2)
    tournament.ends_at = timezone.now() - timedelta(days=1)
    tournament.save(update_fields=['starts_at', 'ends_at'])
    tournament = services.advance_tournament(tournament.pk)
    assert tournament.status == 'finished'
    return tournament


@pytest.mark.django_db(transaction=False)
def test_levels_begin_where_the_step_says_and_titles_come_with_them():
    assert [career.level_xp(level) for level in (1, 2, 3, 4, 10, 40)] == [0, 500, 1650, 3600, 40500, 1872000]
    assert [career.level_of(xp) for xp in (0, 499, 500, 1649, 1650, 40499, 40500)] == [1, 1, 2, 2, 3, 9, 10]
    # What the busiest player of a tournament takes from it still leaves most of the titles ahead
    assert (career.level_of(20_000), career.level_of(200_000)) == (7, 18)
    # Every threshold is the first XP of its level, however high
    for level in range(1, 200):
        assert career.level_of(career.level_xp(level)) == level
        assert career.level_of(career.level_xp(level + 1) - 1) == level
    assert career.title_of(1) == 'Newcomer'
    assert career.title_of(3) == 'Homesteader'
    assert career.title_of(40) == career.title_of(400) == 'Founder'
    assert career.standing(1700) == {
        'level': 3,
        'title': 'Homesteader',
        'xp': 1700,
        'floor': 1650,
        'ceiling': 3600,
        'next_title': {'level': 4, 'title': 'Pioneer', 'xp': 3600},
    }
    assert career.standing(career.level_xp(40))['next_title'] is None


@pytest.mark.django_db(transaction=False)
def test_work_is_worth_the_time_it_takes_at_the_starting_pace():
    # Ten resources an hour by hand, two minutes for lumber, an hour for a building, two hours for a claim
    assert career.work_xp({'timber': 10, 'stone': 5}, 0)['gathering'] == 90
    assert career.work_xp({'lumber': 30, 'bread': 10}, 0)['crafting'] == 90
    assert career.work_xp({'house': 2, 'farm': 1}, 0)['building'] == 180
    assert career.work_xp({}, 3)['settling'] == 360
    # A catapult takes two hours and a stone wall as long
    assert career.work_xp({'catapult': 1, 'stone_wall': 1}, 0)['military'] == 240
    # One uranium ore is twenty hours of searching
    assert career.work_xp({'uranium_ore': 1}, 0)['gathering'] == 1200
    assert career.work_xp({'timber': 1, 'something_retired': 99}, 0) == {
        'gathering': 6,
        'crafting': 0,
        'building': 0,
        'settling': 0,
        'military': 0,
    }


@pytest.mark.django_db(transaction=False)
def test_a_place_and_an_award_add_a_share_of_the_citizens_own_work():
    # Finishing adds the same to everyone. First, second and third place add 15%, 10% and 5%, and each award 5%
    assert career._bonus_xp(10_000, 1, True, 2) == {'finished': 250, 'placement': 1500, 'awards': 1000}
    assert career._bonus_xp(10_000, 2, True, 0) == {'finished': 250, 'placement': 1000, 'awards': 0}
    assert career._bonus_xp(10_000, 3, True, 1) == {'finished': 250, 'placement': 500, 'awards': 500}
    # Winning is worth as much of a tournament to a busy citizen as to a casual one
    assert career._bonus_xp(200_000, 1, True, 4) == {'finished': 250, 'placement': 30_000, 'awards': 40_000}
    # A place below third adds nothing, and neither does one that no other country ended behind
    assert career._bonus_xp(10_000, 4, True, 0)['placement'] == 0
    assert career._bonus_xp(10_000, 1, False, 0)['placement'] == 0
    assert career._bonus_xp(10_000, None, False, 0)['placement'] == 0
    # A share is counted in whole XP
    assert career._bonus_xp(1_999, 1, True, 1) == {'finished': 250, 'placement': 299, 'awards': 99}
    # The bonuses are paid in this order and stop at the citizen's own work, so doing nothing earns nothing
    assert career._bonus_xp(300, 1, True, 6) == {'finished': 250, 'placement': 45, 'awards': 5}
    assert career._bonus_xp(100, 1, True, 6) == {'finished': 100, 'placement': 0, 'awards': 0}
    assert career._bonus_xp(0, 1, True, 6) == {'finished': 0, 'placement': 0, 'awards': 0}


def test_a_finished_tournament_writes_what_each_citizen_takes_from_it(active_game):
    game = active_game
    alice, bob = people(game)
    # 600 XP of gathering, 400 of crafting, 120 of building, and 240 for the catapult and the wall
    worked(game, alice, traded=75, timber=100, lumber=200, house=2, catapult=1, stone_wall=1)
    worked(game, bob, timber=5)
    land_attack(game, 40)
    tournament = finish(game)
    assert tournament.career_recorded_at is not None
    # The rules it was written under are kept with it
    assert Tournament.objects.get(pk=tournament.pk).career_rules == career.RULES
    assert CareerEntry.objects.filter(tournament=tournament).count() == 2

    entry = entry_of(game, alice)
    assert (entry.country_code, entry.country_name, entry.is_leader) == ('US', 'United States', True)
    assert (entry.rank, entry.tied, entry.countries, entry.won) == (1, False, 2, True)
    assert (entry.gathered, entry.crafted, entry.built, entry.settled) == (100, 200, 2, 0)
    assert (entry.firepower, entry.defense, entry.traded) == (80, 100, 75)
    assert entry.awards == ['gatherer', 'crafter', 'builder', 'trader', 'armorer', 'defender']
    assert entry.award_count == 6
    assert entry.xp_sources == {
        'gathering': 600,
        'crafting': 400,
        'building': 120,
        'settling': 0,
        'military': 240,
        'finished': 250,
        # First of two countries: 15% of the 1,360 XP of her own work, and 5% of it for each of her six awards
        'placement': 204,
        'awards': 408,
    }
    assert entry.xp == 2222
    assert (entry.xp_before, entry.ended_at) == (0, tournament.ends_at)

    # Bob's country was beaten by the only other one, so its place earns nothing, and his bonus stops at his work
    entry = entry_of(game, bob)
    assert (entry.rank, entry.won, entry.awards) == (2, False, [])
    assert entry.xp_sources == {
        'gathering': 30,
        'crafting': 0,
        'building': 0,
        'settling': 0,
        'military': 0,
        'finished': 30,
        'placement': 0,
        'awards': 0,
    }
    assert entry.xp == 60

    # A tournament is recorded once
    services.advance_tournament(tournament.pk)
    assert career.record_pending() == []
    assert CareerEntry.objects.filter(tournament=tournament).count() == 2


def test_a_country_placed_first_by_its_production_has_won(active_game):
    game = active_game
    alice, _ = people(game)
    worked(game, alice, timber=500)
    finish(game)
    # With no damage or new plots, her country wins on the timber it gathered.
    entry = entry_of(game, alice)
    assert (entry.rank, entry.tied, entry.won) == (1, False, True)
    # 3,000 for the timber, 250 for seeing it through, 15% of the 3,000 for first place and 5% for the one award
    assert entry.xp_sources['placement'] == 450
    assert entry.xp == 3850


def test_countries_that_share_first_place_have_beaten_nobody(active_game):
    game = active_game
    alice, _ = people(game)
    worked(game, alice, timber=500)
    tournament = finish(game)
    # As a tournament stands that ended before territory and goods placed countries level on score: both are first
    for row in tournament.state['battle']['standings']:
        row['rank'] = 1
    tournament.career_recorded_at = None
    tournament.save(update_fields=['state', 'career_recorded_at'])
    CareerEntry.objects.all().delete()
    assert career.record_pending() == [tournament.pk]
    entry = entry_of(game, alice)
    assert (entry.rank, entry.tied, entry.won) == (1, True, False)
    assert entry.xp_sources['placement'] == 0
    # 3,000 for the timber, 250 for seeing it through and 5% of the 3,000 for the one award
    assert entry.xp == 3400


def test_the_state_tells_a_citizen_what_their_work_is_worth_and_then_what_it_added(active_game):
    game = active_game
    alice, bob = people(game)
    worked(game, alice, timber=100)
    state = snapshot(game['alice'], game['tournament'])
    assert state['career'] == {
        'level': career.standing(0),
        'earned': {'gathering': 600, 'crafting': 0, 'building': 0, 'settling': 0, 'military': 0, 'total': 600},
        'entry': None,
    }
    # Nothing is banked while the tournament is played, and a guest has no career to read
    assert not CareerEntry.objects.exists()
    assert {m['id']: m['level'] for t in state['tribes'] for m in t['members']} == {alice.pk: 1, bob.pk: 1}
    assert snapshot(client_for(), game['tournament'])['career'] is None

    finish(game)
    state = snapshot(game['alice'], game['tournament'])
    assert state['career']['earned'] is None
    assert state['career']['level']['xp'] == 970
    entry = state['career']['entry']
    assert entry['tournament']['id'] == game['tournament'].pk
    assert entry['country'] == {
        'id': game['alice_tribe'],
        'name': 'United States',
        'country_code': 'US',
        'is_leader': True,
    }
    assert entry['standing'] == {'rank': 1, 'tied': False, 'countries': 2, 'score': 0}
    assert entry['xp'] == {
        'gathering': 600,
        'crafting': 0,
        'building': 0,
        'settling': 0,
        'military': 0,
        'finished': 250,
        # First by production: 15% of the 600 XP of her own work, and 5% of it for the one award
        'placement': 90,
        'awards': 30,
        'total': 970,
    }
    assert (entry['level_before'], entry['level'], entry['title'], entry['new_title']) == (1, 2, 'Homesteader', True)
    assert {m['id']: m['level'] for t in state['tribes'] for m in t['members']} == {alice.pk: 2, bob.pk: 1}
    # Someone who was no citizen there reads the results without an entry of their own
    outsider = baker.make('users.User')
    assert snapshot(client_for(outsider), game['tournament'])['career'] == {
        'level': career.standing(0),
        'earned': None,
        'entry': None,
    }


def test_a_career_is_public_and_adds_up_every_finished_tournament(active_game):
    game = active_game
    alice, bob = people(game)
    worked(game, alice, traded=40, timber=100, house=1)
    land_attack(game, 10)
    tournament = finish(game)

    response = client_for().get('/api/tribes/career')
    assert response.status_code == 401
    assert client_for().get('/api/tribes/career', {'user_id': 999999}).status_code == 404

    own = game['alice'].get('/api/tribes/career').data
    assert own == client_for().get('/api/tribes/career', {'user_id': alice.pk}).data
    assert own['user'] == {'id': alice.pk, 'username': alice.username, 'avatar': None}
    # 600 for the timber and 60 for the house, 250 for seeing it through, 99 for first place and 99 for three awards
    assert own['level'] == career.standing(1108)
    assert own['totals'] == {
        'xp': 1108,
        'tournaments': 1,
        'wins': 1,
        'awards': 3,
        'gathered': 100,
        'crafted': 0,
        'built': 1,
        'settled': 0,
        'firepower': 0,
        'defense': 0,
        'traded': 40,
    }
    assert own['place'] == {'rank': 1, 'players': 2}
    assert own['countries']['played'] == [{'country_code': 'US', 'name': 'United States', 'tournaments': 1}]
    assert own['countries']['available'] > 1
    assert [row['tournament']['id'] for row in own['entries']] == [tournament.pk]
    assert own['playing'] == []
    assert own['rules']['titles'][0] == {'level': 1, 'title': 'Newcomer', 'xp': 0}
    assert own['rules']['finished'] == 250
    assert own['rules']['places'] == [
        {'rank': 1, 'percent': 15},
        {'rank': 2, 'percent': 10},
        {'rank': 3, 'percent': 5},
    ]
    assert own['rules']['award_percent'] == 5

    # A player who has finished nothing has a career that has not begun, and the tournaments they are in are named
    newcomer = baker.make('users.User')
    later = services.create_tournament(
        title='Next', starts_at=timezone.now() + timedelta(days=1), max_players=12, actor=game['admin']
    )
    services.add_participant(later.pk, newcomer.pk, actor=game['admin'])
    fresh = client_for(newcomer).get('/api/tribes/career').data
    assert (fresh['level']['level'], fresh['totals']['xp'], fresh['place'], fresh['entries']) == (1, 0, None, [])
    assert [(row['id'], row['status']) for row in fresh['playing']] == [(later.pk, 'upcoming')]

    # The profile carries the career in brief
    games = client_for().get(f'/api/user/{alice.pk}/games').data['tribes']
    assert games['career'] == {'level': own['level'], 'totals': own['totals']}
    assert client_for().get(f'/api/user/{bob.pk}/games').data['tribes']['career']['level']['level'] == 1


def test_the_leaderboard_ranks_all_players_by_any_figure(active_game):
    game = active_game
    alice, bob = people(game)
    worked(game, alice, timber=100, lumber=10)
    worked(game, bob, timber=100, house=3)
    tournament = finish(game)

    board = client_for().get('/api/tribes/leaderboard').data
    assert (board['period'], board['sort'], board['players'], board['you']) == ('all', 'xp', 2, None)
    assert [(row['rank'], row['user']['id']) for row in board['results']] == [(1, bob.pk), (2, alice.pk)]
    top = board['results'][0]
    assert top['user'] == {'id': bob.pk, 'username': bob.username, 'avatar': None}
    assert top['level'] == {'level': career.level_of(top['xp']), 'title': career.title_of(career.level_of(top['xp']))}
    assert (top['tournaments'], top['wins'], top['gathered'], top['built']) == (1, 0, 100, 3)

    # Equal figures share a place, and the reader's own row comes with the page
    board = game['alice'].get('/api/tribes/leaderboard', {'sort': 'gathered'}).data
    assert [(row['rank'], row['user']['id']) for row in board['results']] == [(1, bob.pk), (1, alice.pk)]
    assert (board['you']['rank'], board['you']['user']['id']) == (1, alice.pk)
    board = game['alice'].get('/api/tribes/leaderboard', {'sort': 'crafted', 'limit': 1}).data
    assert [(row['rank'], row['user']['id']) for row in board['results']] == [(1, alice.pk)]
    assert board['players'] == 2

    # A tournament that ended longer ago than the recent period is left out of it, and the level stays the player's own
    assert client_for().get('/api/tribes/leaderboard', {'period': 'recent'}).data['players'] == 2
    CareerEntry.objects.filter(user=bob).update(ended_at=timezone.now() - timedelta(days=31))
    board = game['bob'].get('/api/tribes/leaderboard', {'period': 'recent'}).data
    assert [row['user']['id'] for row in board['results']] == [alice.pk]
    assert (board['players'], board['you']) == (1, None)
    assert board['results'][0]['level']['level'] == career.level_of(entry_of(game, alice).xp)

    for query in ({'sort': 'luck'}, {'period': 'week'}, {'limit': 0}, {'limit': 101}):
        assert client_for().get('/api/tribes/leaderboard', query).status_code == 400

    # A retired tournament counts for nothing, as everywhere else
    Tournament.objects.filter(pk=tournament.pk).update(gameplay_retired_at=timezone.now())
    assert client_for().get('/api/tribes/leaderboard').data['players'] == 0
    assert game['alice'].get('/api/tribes/career').data['totals']['xp'] == 0


def test_tournaments_that_ended_before_careers_were_kept_are_caught_up_oldest_first(active_game):
    game = active_game
    alice, _ = people(game)
    worked(game, alice, timber=100)
    first = finish(game)
    second = earlier(game, alice)

    # As both stood before careers were kept: finished, with nothing written down
    CareerEntry.objects.all().delete()
    Tournament.objects.update(career_recorded_at=None, career_rules=None)
    assert services.sweep_tournaments()['failed'] == []
    # The second ended a day before the first, so it is the one with nothing before it
    rows = {entry.tournament_id: entry for entry in CareerEntry.objects.filter(user=alice)}
    assert (rows[second.pk].xp, rows[second.pk].xp_before) == (0, 0)
    assert (rows[first.pk].xp, rows[first.pk].xp_before) == (970, 0)
    assert not Tournament.objects.filter(career_recorded_at__isnull=True).exists()
    assert career.record_pending() == []


def test_careers_are_written_again_when_the_rules_have_changed(active_game, monkeypatch):
    game = active_game
    alice, bob = people(game)
    worked(game, alice, timber=100)
    worked(game, bob, timber=5)
    first = finish(game)
    second = earlier(game, alice, timber=50)

    def rows():
        return {entry.tournament_id: entry for entry in CareerEntry.objects.filter(user=alice)}

    # Each was written as it finished, so the one that ended earlier counts the other as behind it
    assert (rows()[first.pk].xp, rows()[first.pk].xp_before, rows()[second.pk].xp_before) == (970, 0, 970)
    assert career.record_pending() == []

    # As both stand when they were written before the rules were numbered, under figures that no longer hold
    Tournament.objects.update(career_rules=None)
    CareerEntry.objects.update(xp=5, xp_before=7)
    stale = set(CareerEntry.objects.values_list('pk', flat=True))
    assert services.sweep_tournaments()['failed'] == []
    assert not CareerEntry.objects.filter(pk__in=stale).exists()
    assert CareerEntry.objects.count() == len(stale) == 3
    # They are written oldest first, so every entry counts what the ones before it are worth now
    assert rows()[second.pk].xp > 300
    assert (rows()[second.pk].xp_before, rows()[first.pk].xp_before) == (0, rows()[second.pk].xp)
    assert rows()[first.pk].xp == 970
    assert entry_of(game, bob).xp == 60
    assert set(Tournament.objects.values_list('career_rules', flat=True)) == {career.RULES}
    assert not Tournament.objects.filter(career_recorded_at__isnull=True).exists()
    assert career.record_pending() == []
    assert game['alice'].get('/api/tribes/career').data['totals']['xp'] == 970 + rows()[second.pk].xp

    # A retired tournament counts for nothing and is left as it is
    Tournament.objects.filter(pk=second.pk).update(gameplay_retired_at=timezone.now(), career_rules=None)
    kept = rows()[second.pk].pk
    assert career.record_pending() == []
    assert rows()[second.pk].pk == kept
    Tournament.objects.filter(pk=second.pk).update(gameplay_retired_at=None, career_rules=career.RULES)

    # The next change of the rules does the same
    monkeypatch.setattr(career, 'RULES', career.RULES + 1)
    monkeypatch.setattr(career, 'AWARD_PERCENT', 10)
    assert career.record_pending() == [second.pk, first.pk]
    assert rows()[first.pk].xp_sources['awards'] == 60
    assert (rows()[first.pk].xp, rows()[first.pk].xp_before) == (1000, rows()[second.pk].xp)
    assert set(Tournament.objects.values_list('career_rules', flat=True)) == {career.RULES}
    assert career.record_pending() == []


def test_a_career_that_cannot_be_written_never_stops_a_tournament_from_finishing(active_game, monkeypatch):
    game = active_game
    alice, _ = people(game)
    worked(game, alice, timber=100)

    def broken(production, settled):
        raise RuntimeError('no rules')

    monkeypatch.setattr(career, 'work_xp', broken)
    tournament = finish(game)
    assert tournament.status == 'finished'
    assert tournament.career_recorded_at is None
    assert not CareerEntry.objects.exists()
    # The result still reaches its players, and the career is written once it can be
    assert Notification.objects.filter(
        owner=alice, payload__notification_type=NotificationType.TRIBES_TOURNAMENT_FINISHED.value
    ).exists()
    monkeypatch.undo()
    assert career.record_pending() == [tournament.pk]
    assert entry_of(game, alice).xp == 970


def test_the_result_tells_each_citizen_what_their_career_gained(active_game):
    game = active_game
    alice, bob = people(game)
    worked(game, alice, timber=100)
    finish(game)
    kind = NotificationType.TRIBES_TOURNAMENT_FINISHED.value
    payload = Notification.objects.get(owner=alice, payload__notification_type=kind).payload
    assert payload['career'] == {'xp': 970, 'level_before': 1, 'level': 2, 'title': 'Homesteader', 'new_title': True}
    payload = Notification.objects.get(owner=bob, payload__notification_type=kind).payload
    assert payload['career'] == {'xp': 0, 'level_before': 1, 'level': 1, 'title': 'Newcomer', 'new_title': False}
