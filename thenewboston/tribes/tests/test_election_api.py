"""Election deadlines, ballot privacy and voting permissions through the HTTP API."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from freezegun import freeze_time
from model_bakery import baker

from thenewboston.tribes import services
from thenewboston.tribes.models import ActionReceipt, Activity, TribesControl
from thenewboston.wallets.models import Wallet

from .test_integrity import action, client_for, snapshot

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def election_game(bucky_tnb_wallet, dmitry_tnb_wallet, monkeypatch):
    monkeypatch.setattr(Wallet, 'stream', lambda self: None)
    TribesControl.objects.update_or_create(
        pk=1, defaults={'writes_enabled': True, 'processing_enabled': True, 'transition_completed': True}
    )
    users = {
        'voter': bucky_tnb_wallet.owner,
        'citizen': baker.make('users.User', username='election_citizen', is_active=True),
        'leader': baker.make('users.User', username='election_leader', is_active=True),
        'rival': dmitry_tnb_wallet.owner,
        'outsider': baker.make('users.User', username='election_outsider', is_active=True),
        'unassigned': baker.make('users.User', username='election_unassigned', is_active=True),
    }
    admin = baker.make('users.User', is_staff=True, is_superuser=True)
    with freeze_time(timezone.now()) as clock:
        starts_at = timezone.now() + timedelta(hours=1)
        tournament = services.create_tournament(
            title='Election API tests',
            starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=4),
            max_players=12,
            balance_settings={'election_count': 2, 'election_seconds': 3600},
            actor=admin,
        )
        for role, user in users.items():
            if role != 'outsider':
                services.add_participant(tournament.pk, user.pk, actor=admin)
        countries = {}
        for code, roles in [('US', ('voter', 'citizen', 'leader')), ('IN', ('rival',))]:
            tournament = services.create_country(tournament.pk, country_code=code, actor=admin)
            country_id = tournament.state['tribes'][-1]['id']
            countries[code] = country_id
            for role in roles:
                tournament = services.assign_participant(tournament.pk, users[role].pk, country_id, actor=admin)
        yield {
            'clock': clock,
            'tournament': tournament,
            'country_id': countries['US'],
            'users': users,
            'clients': {role: client_for(user) for role, user in users.items()},
        }


def country_in(state, game):
    return next(country for country in state['tribes'] if country['id'] == game['country_id'])


def elect_first_leader(game):
    for role in ('voter', 'citizen', 'leader'):
        action(game['clients'][role], game['tournament'], 'vote', candidate_id=game['users']['leader'].pk)
    game['clock'].move_to(game['tournament'].starts_at)
    country = country_in(snapshot(game['clients']['leader'], game['tournament']), game)
    assert country['leader_id'] == game['users']['leader'].pk
    return country['elections'][1]


@pytest.mark.parametrize('election_index', [0, 1], ids=['setup-election', 'later-election'])
def test_vote_at_exact_close_is_rejected_and_publishes_only_pre_deadline_ballots(election_game, election_index):
    game = election_game
    tournament, users, clients = game['tournament'], game['users'], game['clients']
    if election_index:
        election = elect_first_leader(game)
    else:
        election = country_in(snapshot(clients['voter'], tournament), game)['elections'][0]
    closes_at = parse_datetime(election['closes_at'])
    game['clock'].move_to(closes_at - timedelta(microseconds=1))
    action(clients['voter'], tournament, 'vote', candidate_id=users['citizen'].pk)

    game['clock'].move_to(closes_at)
    rejected_request = uuid4()
    response = clients['citizen'].post(
        '/api/tribes/actions',
        {
            'tournament_id': tournament.pk,
            'request_id': str(rejected_request),
            'action': 'vote',
            'candidate_id': users['leader'].pk,
        },
        format='json',
    )
    assert response.status_code == 400, response.data
    assert 'Voting is not open.' in str(response.data)
    assert not ActionReceipt.objects.filter(tournament=tournament, request_id=rejected_request).exists()
    # The rejected command must not roll back the election closing transaction.
    tournament.refresh_from_db()
    stored = country_in(tournament.state, game)['elections'][election_index]
    assert stored['closed'] is True
    assert stored['votes'] == {str(users['voter'].pk): users['citizen'].pk}
    assert (stored['outcome'], stored['winner_id']) == ('most_votes', users['citizen'].pk)
    published = country_in(snapshot(client_for(), tournament), game)['elections'][election_index]
    assert published['votes'] == stored['votes']
    assert published['winner_id'] == users['citizen'].pk


def test_state_hides_open_ballots_from_citizens_leader_and_outsiders_then_publishes_them(election_game):
    game = election_game
    tournament, users, clients = game['tournament'], game['users'], game['clients']
    election = elect_first_leader(game)
    game['clock'].move_to(parse_datetime(election['opens_at']))
    snapshot(clients['voter'], tournament)
    activity_count = Activity.objects.filter(tournament=tournament).count()
    action(clients['voter'], tournament, 'vote', candidate_id=users['citizen'].pk)
    action(clients['citizen'], tournament, 'vote', candidate_id=users['leader'].pk)
    assert Activity.objects.filter(tournament=tournament).count() == activity_count

    viewers = [
        (clients['voter'], users['citizen'].pk),
        (clients['citizen'], users['leader'].pk),
        (clients['leader'], None),
        (clients['rival'], None),
        (clients['outsider'], None),
        (client_for(), None),
    ]
    for client, my_vote in viewers:
        country = country_in(snapshot(client, tournament), game)
        assert country['leader_id'] == users['leader'].pk
        ballot = country['elections'][1]
        assert set(ballot) == {'id', 'opens_at', 'closes_at', 'closed', 'winner_id', 'my_vote'}
        assert ballot['my_vote'] == my_vote
        assert ballot['closed'] is False
        assert ballot['winner_id'] is None

    game['clock'].move_to(parse_datetime(election['closes_at']))
    expected_votes = {str(users['voter'].pk): users['citizen'].pk, str(users['citizen'].pk): users['leader'].pk}
    expected_names = {str(users[role].pk): users[role].username for role in ('voter', 'citizen', 'leader')}
    winners = set()
    for client, my_vote in viewers:
        country = country_in(snapshot(client, tournament), game)
        ballot = country['elections'][1]
        assert ballot['closed'] is True
        assert ballot['my_vote'] == my_vote
        assert ballot['votes'] == expected_votes
        assert ballot['usernames'] == expected_names
        assert ballot['outcome'] == 'tie'
        assert ballot['tied'] == sorted([users['citizen'].pk, users['leader'].pk])
        assert ballot['winner_id'] in ballot['tied']
        assert country['leader_id'] == ballot['winner_id']
        winners.add(ballot['winner_id'])
    assert len(winners) == 1


@pytest.mark.parametrize('role', ['outsider', 'unassigned'])
def test_authenticated_spectator_cannot_vote(election_game, role):
    game = election_game
    response = action(
        game['clients'][role],
        game['tournament'],
        'vote',
        candidate_id=game['users']['citizen'].pk,
        expected=403,
    )
    assert response == {'detail': 'Join a country before voting.', 'code': 'tribes_action_forbidden'}
    game['tournament'].refresh_from_db()
    assert all(not country['elections'][0]['votes'] for country in game['tournament'].state['tribes'])
    assert not ActionReceipt.objects.filter(tournament=game['tournament'], actor=game['users'][role]).exists()


@pytest.mark.parametrize('candidate_role', ['rival', 'outsider', 'unassigned'])
def test_non_member_candidate_is_rejected_without_replacing_an_existing_ballot(election_game, candidate_role):
    game = election_game
    tournament, users, clients = game['tournament'], game['users'], game['clients']
    action(clients['voter'], tournament, 'vote', candidate_id=users['citizen'].pk)
    response = action(clients['voter'], tournament, 'vote', candidate_id=users[candidate_role].pk, expected=400)
    assert 'Vote for a current member of your country.' in str(response)
    tournament.refresh_from_db()
    country = country_in(tournament.state, game)
    assert country['elections'][0]['votes'] == {str(users['voter'].pk): users['citizen'].pk}
    assert ActionReceipt.objects.filter(tournament=tournament, actor=users['voter'], action='vote').count() == 1
