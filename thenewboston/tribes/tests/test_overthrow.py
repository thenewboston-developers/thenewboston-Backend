"""A country's citizens replace their leader between elections, by a vote of more than half of them."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError as SettingsError
from django.utils import timezone
from freezegun import freeze_time
from model_bakery import baker
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from thenewboston.notifications.consumers import NotificationConsumer
from thenewboston.notifications.models import Notification
from thenewboston.tribes import services
from thenewboston.tribes.accounting_models import TribesControl
from thenewboston.tribes.balance import resolve_balance
from thenewboston.tribes.models import Activity, Tournament
from thenewboston.tribes.rules import catalog
from thenewboston.wallets.models import Wallet

from .test_integrity import action, client_for, snapshot

pytestmark = pytest.mark.django_db(transaction=True)

# How long a vote stays open in these games
WINDOW = timedelta(hours=1)
CITIZENS = ('alice', 'bob', 'carol', 'dave')


def act(game, name, action_name, **data):
    return services.perform_action(
        game[name],
        {'action': action_name, 'tournament_id': game['tournament'].pk, 'request_id': str(uuid4()), **data},
    )


def country(state, country_id):
    return next(row for row in state['tribes'] if row['id'] == country_id)


def own(game, name='alice'):
    """The United States as one of the players is sent it."""
    return country(services.get_state(game[name], game['tournament'].pk), game['us'])


def stored(game):
    """The United States as the tournament keeps it, with what no player is sent."""
    return country(Tournament.objects.get(pk=game['tournament'].pk).state, game['us'])


def start(game, name='bob', candidate='carol'):
    """Call a vote and answer what it looks like to whoever called it."""
    state = act(game, name, 'start_overthrow', candidate_id=game[candidate].pk)
    return country(state, game['us'])['overthrows'][-1]


def vote(game, name, choice, overthrow_id=None):
    overthrow_id = overthrow_id or stored(game)['overthrows'][-1]['id']
    state = act(game, name, 'vote_overthrow', overthrow_id=overthrow_id, choice=choice)
    return country(state, game['us'])


def record(game):
    """The country's record, oldest first, as the lines its citizens read."""
    entries = Activity.objects.filter(tournament=game['tournament'], tribe_id=game['us']).order_by('pk')
    return [(entry.user_id, entry.text) for entry in entries]


def told(user, *kinds):
    found = Notification.objects.filter(owner=user).order_by('pk')
    if kinds:
        found = found.filter(payload__notification_type__in=[f'TRIBES_{kind}' for kind in kinds])
    return list(found)


@pytest.fixture
def make_game(bucky_tnb_wallet, dmitry_tnb_wallet, monkeypatch):
    """Builds a tournament an hour into play. Alice leads the United States and its three other citizens, and Erin
    is the only citizen of India. Bob and Erin hold TNB."""
    monkeypatch.setattr(Wallet, 'stream', lambda self: None)
    monkeypatch.setattr(Notification, 'stream', lambda notification: None)
    monkeypatch.setattr(NotificationConsumer, 'stream_removal', lambda *, owner_id, notification_id: None)
    TribesControl.objects.update_or_create(
        pk=1, defaults={'writes_enabled': True, 'processing_enabled': True, 'transition_completed': True}
    )
    clocks = []

    def build(**balance):
        admin = baker.make('users.User', is_staff=True, is_superuser=True)
        people = {
            'alice': baker.make('users.User', username='alice', is_active=True),
            'bob': bucky_tnb_wallet.owner,
            'carol': baker.make('users.User', username='carol', is_active=True),
            'dave': baker.make('users.User', username='dave', is_active=True),
            'erin': dmitry_tnb_wallet.owner,
        }
        freezer = freeze_time('2026-12-10 12:00:00')
        clock = freezer.start()
        clocks.append(freezer)
        kickoff = timezone.now() + timedelta(hours=1)
        tournament = services.create_tournament(
            title='Overthrow',
            starts_at=kickoff,
            ends_at=kickoff + timedelta(days=2),
            max_players=12,
            actor=admin,
            balance_settings={'overthrow_seconds': int(WINDOW.total_seconds()), **balance},
        )
        game = {**people, 'admin': admin, 'clock': clock, 'kickoff': kickoff, 'tournament': tournament}
        for code, key, names in (('US', 'us', CITIZENS), ('IN', 'india', ('erin',))):
            created = services.create_country(tournament.pk, country_code=code, actor=admin)
            game[key] = created.state['tribes'][-1]['id']
            for name in names:
                services.add_participant(tournament.pk, people[name].pk, actor=admin)
                services.assign_participant(tournament.pk, people[name].pk, game[key], actor=admin)
        for name in CITIZENS:
            act(game, name, 'vote', candidate_id=people['alice'].pk)
        act(game, 'erin', 'vote', candidate_id=people['erin'].pk)
        clock.move_to(kickoff + timedelta(hours=1))
        assert own(game)['leader_id'] == people['alice'].pk
        return game

    yield build
    for freezer in clocks:
        freezer.stop()


@pytest.fixture
def game(make_game):
    return make_game()


def free_house_in_india(game):
    """A country takes in a citizen only while it has a house free."""
    tournament = Tournament.objects.get(pk=game['tournament'].pk)
    country(tournament.state, game['india'])['shelter'] += 1
    tournament.save(update_fields=['state'])


def move_to_india(game, name):
    applied = act(game, name, 'apply_join', tribe_id=game['india'])
    application = next(row for row in applied['applications'] if row['status'] == 'pending')
    act(game, 'erin', 'approve_join', application_id=application['id'])


def test_any_citizen_calls_a_vote_and_is_counted_for_it(game):
    opened = start(game, 'bob', 'carol')
    assert opened == {
        'id': opened['id'],
        'proposer_id': game['bob'].pk,
        'leader_id': game['alice'].pk,
        'candidate_id': game['carol'].pk,
        'opened_at': timezone.now().isoformat(),
        'closes_at': (timezone.now() + WINDOW).isoformat(),
        'status': 'open',
        'closed_at': None,
        'usernames': {
            str(game['bob'].pk): game['bob'].username,
            str(game['alice'].pk): 'alice',
            str(game['carol'].pk): 'carol',
        },
        'in_favor': 1,
        'against': 0,
        'members': 4,
        'needed': 3,
        'my_vote': 'for',
    }
    # Nothing has changed yet, and nobody else has voted
    assert own(game, 'carol')['leader_id'] == game['alice'].pk
    assert own(game, 'carol')['overthrows'][-1]['my_vote'] is None
    assert record(game)[-1] == (game['bob'].pk, 'called a vote to replace alice with carol as leader.')


def test_more_than_half_in_favor_replaces_the_leader_who_stays_a_citizen(game):
    start(game, 'bob', 'carol')
    # Two of four is half, which is not more than half
    halfway = vote(game, 'carol', 'for')
    assert halfway['leader_id'] == game['alice'].pk
    assert (halfway['overthrows'][-1]['status'], halfway['overthrows'][-1]['in_favor']) == ('open', 2)

    decided = vote(game, 'dave', 'for')
    assert decided['leader_id'] == game['carol'].pk
    assert {member['id'] for member in decided['members']} == {game[name].pk for name in CITIZENS}
    result = decided['overthrows'][-1]
    assert (result['status'], result['in_favor'], result['against'], result['members']) == ('passed', 3, 0, 4)
    assert result['closed_at'] == timezone.now().isoformat()
    # Every vote is public to the country once it has ended, as the ballots of an election are
    assert result['votes'] == {str(game[name].pk): 'for' for name in ('bob', 'carol', 'dave')}
    assert record(game)[-1] == (
        None,
        'The vote to replace alice passed with 3 of 4 citizens in favor. carol now leads United States, and alice '
        'stays a citizen.',
    )

    # The former leader is a citizen like any other: she no longer does what only a leader does, and can be removed
    newcomer = baker.make('users.User', username='newcomer', is_active=True)
    with pytest.raises(PermissionDenied, match='elected leader'):
        act(game, 'alice', 'invite', user_id=newcomer.pk)
    act(game, 'carol', 'invite', user_id=newcomer.pk)
    removed = act(game, 'carol', 'remove_member', user_id=game['alice'].pk)
    assert game['alice'].pk not in {member['id'] for member in country(removed, game['us'])['members']}


def test_half_or_more_against_ends_the_vote_and_keeps_the_leader(game):
    start(game, 'bob', 'carol')
    assert vote(game, 'alice', 'against')['overthrows'][-1]['status'] == 'open'
    decided = vote(game, 'dave', 'against')
    result = decided['overthrows'][-1]
    assert decided['leader_id'] == game['alice'].pk
    assert (result['status'], result['in_favor'], result['against'], result['members']) == ('rejected', 1, 2, 4)
    assert record(game)[-1] == (
        None,
        'The vote to replace alice with carol failed: 2 of 4 citizens voted against it. alice stays leader.',
    )


def test_a_vote_can_be_changed_until_the_vote_is_decided(game):
    opened = start(game, 'bob', 'carol')
    assert vote(game, 'carol', 'against')['overthrows'][-1]['against'] == 1
    changed = vote(game, 'carol', 'for')['overthrows'][-1]
    assert (changed['in_favor'], changed['against'], changed['my_vote']) == (2, 0, 'for')
    assert vote(game, 'dave', 'for')['leader_id'] == game['carol'].pk
    with pytest.raises(ValidationError, match='This vote has ended'):
        vote(game, 'alice', 'against', opened['id'])
    assert stored(game)['overthrows'][-1]['votes'] == {str(game[name].pk): 'for' for name in ('bob', 'carol', 'dave')}


def test_a_vote_that_runs_out_of_time_changes_nothing_and_its_caller_waits_to_call_another(game):
    opened = start(game, 'bob', 'carol')
    vote(game, 'dave', 'for')
    game['clock'].move_to(timezone.now() + WINDOW)
    after = own(game, 'bob')
    result = after['overthrows'][-1]
    assert after['leader_id'] == game['alice'].pk
    assert (result['status'], result['closed_at']) == ('expired', opened['closes_at'])
    assert record(game)[-1] == (
        None,
        'The vote to replace alice with carol ran out of time with 2 of 4 citizens in favor. It needed 3. alice '
        'stays leader.',
    )

    # Bob waits as long as a vote lasts. Any other citizen can call one at once.
    game['clock'].move_to(timezone.now() + timedelta(minutes=35))
    viewer = services.get_state(game['bob'], game['tournament'].pk)['viewer']
    assert viewer['overthrow_wait_until'] == (timezone.now() + timedelta(minutes=25)).isoformat()
    with pytest.raises(ValidationError, match='You can call another in 25 minutes'):
        start(game, 'bob', 'dave')
    assert services.get_state(game['dave'], game['tournament'].pk)['viewer']['overthrow_wait_until'] is None
    assert start(game, 'dave', 'dave')['status'] == 'open'
    vote(game, 'alice', 'against')
    vote(game, 'carol', 'against')

    game['clock'].move_to(timezone.now() + timedelta(minutes=25))
    assert services.get_state(game['bob'], game['tournament'].pk)['viewer']['overthrow_wait_until'] is None
    assert start(game, 'bob', 'dave')['status'] == 'open'


def test_who_can_be_proposed_and_by_whom(game):
    outsider = baker.make('users.User', username='outsider', is_active=True)
    game['outsider'] = outsider
    with pytest.raises(PermissionDenied, match='Join a country before voting'):
        start(game, 'outsider', 'carol')
    with pytest.raises(ValidationError, match='Propose a current citizen of your country'):
        start(game, 'bob', 'erin')
    with pytest.raises(ValidationError, match='alice already leads the country'):
        start(game, 'bob', 'alice')
    with pytest.raises(ValidationError, match='candidate_id must be a whole number'):
        act(game, 'bob', 'start_overthrow')

    # A citizen may propose themself, and one vote is open at a time
    assert start(game, 'bob', 'bob')['candidate_id'] == game['bob'].pk
    assert record(game)[-1] == (game['bob'].pk, 'called a vote to take over from alice as leader.')
    with pytest.raises(ValidationError, match='A vote to replace the leader is already open'):
        start(game, 'carol', 'carol')
    with pytest.raises(ValidationError, match='Choose a valid choice'):
        vote(game, 'carol', 'maybe')
    vote(game, 'alice', 'against')
    vote(game, 'carol', 'against')

    # The leader is a citizen too, and may propose whoever should follow her
    assert start(game, 'alice', 'dave')['proposer_id'] == game['alice'].pk
    assert record(game)[-1] == (game['alice'].pk, 'called a vote to hand the leadership to dave.')


def test_no_vote_is_called_before_a_country_has_a_leader(make_game):
    game = make_game()
    admin = game['admin']
    with freeze_time(timezone.now()):
        tournament = services.create_tournament(
            title='Before kickoff', starts_at=timezone.now() + timedelta(days=1), max_players=12, actor=admin
        )
        created = services.create_country(tournament.pk, country_code='US', actor=admin)
        for name in ('alice', 'bob'):
            services.add_participant(tournament.pk, game[name].pk, actor=admin)
            services.assign_participant(tournament.pk, game[name].pk, created.state['tribes'][-1]['id'], actor=admin)
        with pytest.raises(ValidationError, match='once the tournament has started'):
            act({**game, 'tournament': tournament}, 'bob', 'start_overthrow', candidate_id=game['bob'].pk)


def test_only_the_countrys_own_citizens_see_the_vote_and_vote_in_it(game):
    opened = start(game, 'bob', 'carol')
    with pytest.raises(NotFound, match='Vote not found'):
        vote(game, 'erin', 'for', opened['id'])
    for viewer in (game['erin'], None):
        seen = country(services.get_state(viewer, game['tournament'].pk), game['us'])
        assert seen['overthrows'] is None
    # While it is open a citizen is sent the count and their own vote, never who voted which way
    for name in CITIZENS:
        assert 'votes' not in own(game, name)['overthrows'][-1]
    assert own(game, 'erin')['overthrows'] is None
    assert country(services.get_state(game['erin'], game['tournament'].pk), game['india'])['overthrows'] == []


def test_the_leader_cannot_remove_citizens_while_the_vote_is_open(game):
    start(game, 'bob', 'carol')
    with pytest.raises(ValidationError, match='while a vote to replace the leader is open'):
        act(game, 'alice', 'remove_member', user_id=game['bob'].pk)
    check = services.check_removal(game['alice'], {'tournament_id': game['tournament'].pk, 'user_id': game['bob'].pk})
    assert (check['ok'], check['detail']) == (
        False,
        'Citizens cannot be removed while a vote to replace the leader is open.',
    )
    vote(game, 'alice', 'against')
    vote(game, 'dave', 'against')
    removed = act(game, 'alice', 'remove_member', user_id=game['bob'].pk)
    assert game['bob'].pk not in {member['id'] for member in country(removed, game['us'])['members']}


def test_a_citizen_who_leaves_takes_their_vote_and_the_votes_left_can_decide_it(game):
    free_house_in_india(game)
    start(game, 'carol', 'carol')
    vote(game, 'dave', 'for')
    assert vote(game, 'bob', 'against')['overthrows'][-1]['status'] == 'open'
    # Two of four were for it. With Bob gone they are two of three.
    move_to_india(game, 'bob')
    after = own(game)
    result = after['overthrows'][-1]
    assert after['leader_id'] == game['carol'].pk
    assert (result['status'], result['in_favor'], result['against'], result['members']) == ('passed', 2, 0, 3)
    assert str(game['bob'].pk) not in result['votes']


def test_a_vote_ends_when_the_proposed_leader_leaves_the_country(game):
    free_house_in_india(game)
    start(game, 'carol', 'bob')
    move_to_india(game, 'bob')
    after = own(game)
    assert after['leader_id'] == game['alice'].pk
    assert after['overthrows'][-1]['status'] == 'candidate_left'
    assert after['overthrows'][-1]['usernames'][str(game['bob'].pk)] == game['bob'].username
    assert record(game)[-1] == (
        None,
        f'The vote to replace alice with {game["bob"].username} ended, because {game["bob"].username} left the '
        'country.',
    )
    # That was nobody's answer to Carol, so she does not wait to call another
    assert start(game, 'carol', 'dave')['status'] == 'open'


def test_an_election_that_closes_first_ends_the_vote_and_none_is_called_while_one_is_open(make_game):
    # A second election a day after kickoff, open for its last hour. A vote to replace the leader stays open for two.
    game = make_game(election_count=2, election_seconds=3600, overthrow_seconds=7200)
    closes_at = game['kickoff'] + timedelta(days=1)
    game['clock'].move_to(closes_at - timedelta(minutes=90))
    start(game, 'bob', 'carol')
    game['clock'].move_to(closes_at - timedelta(minutes=30))
    for name in CITIZENS:
        act(game, name, 'vote', candidate_id=game['dave'].pk)
    game['clock'].move_to(closes_at)
    after = own(game)
    result = after['overthrows'][-1]
    assert after['leader_id'] == game['dave'].pk
    assert (result['status'], result['closed_at']) == ('superseded', closes_at.isoformat())
    assert record(game)[-1] == (
        None,
        'The vote to replace alice with carol ended without a result, because election 2 closed first.',
    )
    # The election's result says who leads, so the end of the vote is not announced on its own
    assert told(game['alice'], 'OVERTHROW_OPENED', 'OVERTHROW_CLOSED') == []
    assert [row.payload['winner']['id'] for row in told(game['alice'], 'ELECTION_CLOSED')][-1] == game['dave'].pk


def test_a_vote_is_not_called_while_an_election_is_open(make_game):
    game = make_game(election_count=2, election_seconds=3600)
    game['clock'].move_to(game['kickoff'] + timedelta(hours=23, minutes=30))
    with pytest.raises(ValidationError, match='An election is open'):
        start(game, 'bob', 'carol')


def test_a_vote_that_ran_out_before_an_election_closed_is_not_ended_by_the_election(make_game):
    game = make_game(election_count=2, election_seconds=3600)
    closes_at = game['kickoff'] + timedelta(days=1)
    game['clock'].move_to(closes_at - timedelta(minutes=90))
    opened = start(game, 'bob', 'carol')
    # Nobody looks at the game until after the election has closed
    game['clock'].move_to(closes_at + timedelta(minutes=5))
    result = own(game)['overthrows'][-1]
    assert (result['status'], result['closed_at']) == ('expired', opened['closes_at'])


def test_a_vote_ends_with_the_tournament(game):
    ends_at = game['tournament'].ends_at
    game['clock'].move_to(ends_at - timedelta(minutes=20))
    opened = start(game, 'bob', 'carol')
    assert opened['closes_at'] == ends_at.isoformat()
    game['clock'].move_to(ends_at)
    state = services.get_state(game['alice'], game['tournament'].pk)
    assert state['tournament']['status'] == 'finished'
    assert country(state, game['us'])['overthrows'][-1]['status'] == 'expired'
    # The results are the news then
    assert told(game['alice'], 'OVERTHROW_OPENED', 'OVERTHROW_CLOSED') == []


def test_citizens_are_called_to_vote_and_told_how_it_ended(game):
    tournament = game['tournament']
    newcomer = baker.make('users.User', username='waiting_newcomer', is_active=True)
    baker.make('wallets.Wallet', balance=100, currency=Wallet.objects.get(owner=game['bob']).currency, owner=newcomer)
    game['newcomer'] = newcomer
    application = act(game, 'newcomer', 'apply_join', tribe_id=game['us'])['applications'][-1]
    [waiting] = told(game['alice'], 'APPLICATION_RECEIVED')

    opened = start(game, 'bob', 'carol')
    country_named = {'id': game['us'], 'name': 'United States', 'country_code': 'US'}
    people = {
        'leader': {'id': game['alice'].pk, 'username': 'alice'},
        'candidate': {'id': game['carol'].pk, 'username': 'carol'},
    }
    calls = {}
    for name in ('alice', 'carol', 'dave'):
        [calls[name]] = told(game[name], 'OVERTHROW_OPENED')
        assert calls[name].payload == {
            'notification_type': 'TRIBES_OVERTHROW_OPENED',
            'tournament_id': tournament.pk,
            'tournament_title': 'Overthrow',
            'tribe': country_named,
            'overthrow_id': opened['id'],
            'closes_at': opened['closes_at'],
            'proposer': {'id': game['bob'].pk, 'username': game['bob'].username, 'avatar': None},
            **people,
        }
        assert not calls[name].is_read
    # Whoever called the vote is for it already
    assert told(game['bob'], 'OVERTHROW_OPENED') == []

    vote(game, 'carol', 'for')
    calls['carol'].refresh_from_db()
    assert (calls['carol'].is_read, calls['carol'].payload['done']) == (True, True)
    calls['alice'].refresh_from_db()
    assert not calls['alice'].is_read

    vote(game, 'dave', 'for')
    # How it ended takes the place of the call to vote. Dave's own vote decided it, so he is not told.
    assert Notification.objects.filter(payload__notification_type='TRIBES_OVERTHROW_OPENED').count() == 0
    assert told(game['dave'], 'OVERTHROW_CLOSED') == []
    for name in ('alice', 'bob', 'carol'):
        [closed] = told(game[name], 'OVERTHROW_CLOSED')
        assert closed.payload == {
            'notification_type': 'TRIBES_OVERTHROW_CLOSED',
            'tournament_id': tournament.pk,
            'tournament_title': 'Overthrow',
            'tribe': country_named,
            'overthrow_id': opened['id'],
            'status': 'passed',
            'in_favor': 3,
            'against': 0,
            'members': 4,
            **people,
        }
    # The application that waited for Alice now waits for Carol
    assert told(game['alice'], 'APPLICATION_RECEIVED') == []
    [inherited] = told(game['carol'], 'APPLICATION_RECEIVED')
    assert inherited.payload == {**waiting.payload, 'application_id': application['id']}


def test_a_citizen_who_leaves_loses_their_call_to_vote(game):
    free_house_in_india(game)
    start(game, 'carol', 'dave')
    assert len(told(game['bob'], 'OVERTHROW_OPENED')) == 1
    move_to_india(game, 'bob')
    assert told(game['bob'], 'OVERTHROW_OPENED') == []
    assert len(told(game['alice'], 'OVERTHROW_OPENED')) == 1


def test_votes_through_the_api(game):
    tournament = game['tournament']
    clients = {name: client_for(game[name]) for name in (*CITIZENS, 'erin')}
    state = action(clients['bob'], tournament, 'start_overthrow', candidate_id=game['carol'].pk)
    opened = country(state, game['us'])['overthrows'][-1]
    assert (opened['status'], opened['my_vote'], opened['needed']) == ('open', 'for', 3)
    assert state['catalog']['balance']['overthrow_seconds'] == int(WINDOW.total_seconds())

    refused = action(
        clients['carol'], tournament, 'vote_overthrow', expected=400, overthrow_id=opened['id'], choice='yes'
    )
    assert 'Choose a valid choice.' in str(refused)
    action(clients['erin'], tournament, 'vote_overthrow', expected=404, overthrow_id=opened['id'], choice='for')
    action(client_for(), tournament, 'vote_overthrow', expected=401, overthrow_id=opened['id'], choice='for')

    # A request that is sent again after an uncertain answer is counted once
    request_id = uuid4()
    for _ in range(2):
        action(
            clients['carol'],
            tournament,
            'vote_overthrow',
            request_id=request_id,
            overthrow_id=opened['id'],
            choice='for',
        )
    assert country(snapshot(clients['carol'], tournament), game['us'])['overthrows'][-1]['in_favor'] == 2
    decided = action(clients['dave'], tournament, 'vote_overthrow', overthrow_id=opened['id'], choice='for')
    assert country(decided, game['us'])['leader_id'] == game['carol'].pk
    # Other countries and visitors see the new leader and nothing of the vote
    for client in (clients['erin'], client_for()):
        seen = country(snapshot(client, tournament), game['us'])
        assert (seen['leader_id'], seen['overthrows']) == (game['carol'].pk, None)


def test_how_long_a_vote_stays_open_is_a_tournament_setting():
    assert resolve_balance()['overthrow_seconds'] == 86400
    assert catalog(resolve_balance({'overthrow_seconds': 600}))['balance']['overthrow_seconds'] == 600
    for value in (0, 86401, '3600', 1.5):
        with pytest.raises(SettingsError):
            resolve_balance({'overthrow_seconds': value})
