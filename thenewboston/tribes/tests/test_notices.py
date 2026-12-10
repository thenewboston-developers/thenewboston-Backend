"""What players are told about a tournament while they are away from it."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from freezegun import freeze_time
from model_bakery import baker
from rest_framework.exceptions import ValidationError

from thenewboston.notifications.consumers import NotificationConsumer
from thenewboston.notifications.models import Notification
from thenewboston.tribes import notices, services
from thenewboston.tribes.accounting_models import TribesControl
from thenewboston.wallets.models import Wallet

from .test_country_economy import act as work, add_citizen, fresh, land, resource_plot, seed_goods
from .test_election_lifecycle import act, build_indian_house

pytestmark = pytest.mark.django_db(transaction=True)

INDIA = {'id': 2, 'name': 'India', 'country_code': 'IN'}
UNITED_STATES = {'id': 1, 'name': 'United States', 'country_code': 'US'}


def APPLYING(game):  # noqa: N802
    """A moment in the election game when Alice is sure to lead the United States: its second vote is still open."""
    return game['start'] + timedelta(hours=1, minutes=30)


@pytest.fixture(autouse=True)
def streamed(monkeypatch):
    """The notifications pushed to open pages, in the order they were pushed."""
    sent = []
    monkeypatch.setattr(Notification, 'stream', lambda notification: sent.append(notification.pk))
    return sent


@pytest.fixture(autouse=True)
def withdrawn(monkeypatch):
    """The notifications open pages were told to drop, as (owner, notification)."""
    dropped = []
    monkeypatch.setattr(
        NotificationConsumer,
        'stream_removal',
        lambda *, owner_id, notification_id: dropped.append((owner_id, notification_id)),
    )
    return dropped


@pytest.fixture
def lobby(bucky_tnb_wallet, dmitry_tnb_wallet, monkeypatch):
    """A tournament a day before kickoff. Its two countries have no citizens yet."""
    monkeypatch.setattr(Wallet, 'stream', lambda self: None)
    TribesControl.objects.update_or_create(
        pk=1, defaults={'writes_enabled': True, 'processing_enabled': True, 'transition_completed': True}
    )
    admin = baker.make('users.User', is_staff=True, is_superuser=True)
    alice, bob = bucky_tnb_wallet.owner, dmitry_tnb_wallet.owner
    carol = baker.make('users.User', username='lobby_carol', is_active=True)
    with freeze_time('2026-12-10 12:00:00'):
        start = timezone.now() + timedelta(days=1)
        tournament = services.create_tournament(title='Lobby', starts_at=start, max_players=12, actor=admin)
        services.create_country(tournament.pk, country_code='US', actor=admin)
        services.create_country(tournament.pk, country_code='IN', actor=admin)
        for user in (alice, bob, carol):
            services.add_participant(tournament.pk, user.pk, actor=admin)
        yield {'admin': admin, 'alice': alice, 'bob': bob, 'carol': carol, 'start': start, 'tournament': tournament}


def told(user, *kinds):
    """What a player was told, oldest first. Limited to the kinds named, when any are."""
    found = Notification.objects.filter(owner=user).order_by('pk')
    if kinds:
        found = found.filter(payload__notification_type__in=[f'TRIBES_{kind}' for kind in kinds])
    return list(found)


def kinds(user):
    return [notification.payload['notification_type'].removeprefix('TRIBES_') for notification in told(user)]


def person(user):
    return {'id': user.pk, 'username': user.username, 'avatar': None}


def payload(game, kind, tribe, **details):
    return {
        'notification_type': f'TRIBES_{kind}',
        'tournament_id': game['tournament'].pk,
        'tournament_title': game['tournament'].title,
        'tribe': tribe,
        **details,
    }


def place(game, user, country_id):
    services.assign_participant(game['tournament'].pk, user.pk, country_id, actor=game['admin'])


# Elections


def test_a_player_placed_in_a_country_is_called_to_vote_for_its_first_leader(lobby, streamed, withdrawn):
    game = lobby
    place(game, game['alice'], 1)
    [call] = told(game['alice'])
    assert call.payload == payload(
        game, 'ELECTION_OPENED', UNITED_STATES, election_id=1, closes_at=game['start'].isoformat()
    )
    assert not call.is_read
    assert streamed == [call.pk]

    # A second citizen is told too, and the first is not told again
    place(game, game['carol'], 1)
    [second] = told(game['carol'])
    assert second.payload == call.payload
    assert told(game['alice']) == [call]
    assert withdrawn == []

    # The call to vote follows a player who is moved to another country, and leaves with one who is taken out.
    # Either way it leaves the pages they have open too.
    place(game, game['carol'], 2)
    [moved] = told(game['carol'])
    assert moved.payload['tribe'] == INDIA
    services.remove_participant(game['tournament'].pk, game['carol'].pk, actor=game['admin'])
    assert told(game['carol']) == []
    assert withdrawn == [(game['carol'].pk, second.pk), (game['carol'].pk, moved.pk)]
    assert 'notified' not in services.get_state(game['alice'], game['tournament'].pk)


def test_voting_settles_the_call_to_vote(lobby, streamed):
    game = lobby
    place(game, game['alice'], 1)
    place(game, game['carol'], 1)
    act(game, game['alice'], 'vote', candidate_id=game['carol'].pk)
    [call] = told(game['alice'])
    assert call.is_read and call.payload['done'] is True
    assert streamed.count(call.pk) == 2
    [waiting] = told(game['carol'])
    assert not waiting.is_read and 'done' not in waiting.payload

    # Changing the vote is no news
    act(game, game['alice'], 'vote', candidate_id=game['alice'].pk)
    assert streamed.count(call.pk) == 2


def test_a_rescheduled_tournament_corrects_the_call_to_vote(lobby):
    game = lobby
    place(game, game['alice'], 1)
    later = game['start'] + timedelta(days=2)
    services.update_tournament(
        game['tournament'].pk, title='Lobby', starts_at=later, max_players=12, actor=game['admin']
    )
    services.advance_tournament(game['tournament'].pk)
    [call] = told(game['alice'])
    assert call.payload['closes_at'] == later.isoformat()
    assert not call.is_read


def test_the_result_of_an_election_takes_the_place_of_the_call_to_vote(election_game, withdrawn):
    game = election_game
    tournament = game['tournament']
    # The fixture has voted and kicked off: the first election is closed
    for user, winner, country in (
        (game['alice'], game['alice'], UNITED_STATES),
        (game['carol'], game['alice'], UNITED_STATES),
        (game['bob'], game['bob'], INDIA),
    ):
        [result] = told(user)
        assert result.payload == payload(
            game,
            'ELECTION_CLOSED',
            country,
            election_id=1,
            outcome='most_votes',
            winner={'id': winner.pk, 'username': winner.username},
        )
        assert not result.is_read

    with freeze_time(game['start'] + timedelta(hours=1)):
        services.advance_tournament(tournament.pk)
        services.advance_tournament(tournament.pk)
        closes_at = (game['start'] + timedelta(hours=2)).isoformat()
        calls = []
        for user in (game['alice'], game['carol'], game['bob']):
            [call] = told(user, 'ELECTION_OPENED')
            assert (call.payload['election_id'], call.payload['closes_at']) == (2, closes_at)
            calls.append((user.pk, call.pk))
        del withdrawn[:]
        act(game, game['alice'], 'vote', candidate_id=game['carol'].pk)
        act(game, game['carol'], 'vote', candidate_id=game['carol'].pk)

    with freeze_time(game['start'] + timedelta(hours=2)):
        services.advance_tournament(tournament.pk)
        assert kinds(game['alice']) == ['ELECTION_CLOSED', 'ELECTION_CLOSED']
        assert sorted(withdrawn) == sorted(calls)
        assert told(game['alice'])[-1].payload['winner'] == {'id': game['carol'].pk, 'username': 'election_carol'}
        # Bob is alone in India and did not vote, so the draw could only pick him
        assert told(game['bob'])[-1].payload['outcome'] == 'no_votes'

    # A tournament of six hours is too short for a warning a day before it ends
    assert not Notification.objects.filter(payload__notification_type='TRIBES_TOURNAMENT_ENDING').exists()


# Requests to join


def test_an_application_reaches_the_leader_and_its_answer_reaches_the_applicant(election_game, streamed):
    game = election_game
    build_indian_house(game)
    # The applicant pays the immigration fee
    baker.make('wallets.Wallet', balance=100, currency=game['alice_wallet'].currency, owner=game['carol'])
    with freeze_time(APPLYING(game)):
        application = act(game, game['carol'], 'apply_join', tribe_id=game['india'], payer='personal')['applications'][
            -1
        ]
        [received] = told(game['bob'], 'APPLICATION_RECEIVED')
        assert received.payload == payload(
            game,
            'APPLICATION_RECEIVED',
            INDIA,
            application_id=application['id'],
            applicant=person(game['carol']),
            status='pending',
        )
        assert not received.is_read
        assert told(game['carol'], 'APPLICATION_ANSWERED') == []

        act(game, game['bob'], 'approve_join', application_id=application['id'])
        [answer] = told(game['carol'], 'APPLICATION_ANSWERED')
        assert answer.payload == payload(
            game,
            'APPLICATION_ANSWERED',
            INDIA,
            application_id=application['id'],
            leader=person(game['bob']),
            status='accepted',
        )
        # What waited for the leader shows how it ended, on the pages they have open too
        [received] = told(game['bob'], 'APPLICATION_RECEIVED')
        assert (received.payload['status'], received.is_read) == ('accepted', True)
        assert streamed[-2:] == [received.pk, answer.pk]


def test_a_rejected_application_is_answered_and_one_taken_back_only_stops_waiting(election_game):
    game = election_game
    baker.make('wallets.Wallet', balance=100, currency=game['alice_wallet'].currency, owner=game['carol'])
    with freeze_time(APPLYING(game)):
        first = act(game, game['carol'], 'apply_join', tribe_id=game['india'])['applications'][-1]
        act(game, game['bob'], 'reject_join', application_id=first['id'])
        [answer] = told(game['carol'], 'APPLICATION_ANSWERED')
        assert answer.payload['status'] == 'rejected'

        second = act(game, game['carol'], 'apply_join', tribe_id=game['india'])['applications'][-1]
        act(game, game['carol'], 'cancel_application', application_id=second['id'])
        rejected, cancelled = told(game['bob'], 'APPLICATION_RECEIVED')
        assert (rejected.payload['status'], rejected.is_read) == ('rejected', True)
        assert (cancelled.payload['status'], cancelled.is_read) == ('cancelled', True)
        assert told(game['carol'], 'APPLICATION_ANSWERED') == [answer]


def test_an_invitation_reaches_the_player_and_their_answer_reaches_the_inviter(election_game):
    game = election_game
    guest = baker.make('users.User', username='invited_guest', is_active=True)
    shy = baker.make('users.User', username='invited_shy', is_active=True)
    build_indian_house(game)
    with freeze_time(game['start'] + timedelta(hours=2)):
        invitation = act(game, game['bob'], 'invite', user_id=guest.pk, payer='inviter')['applications'][-1]
        [received] = told(guest)
        assert received.payload == payload(
            game,
            'INVITATION_RECEIVED',
            INDIA,
            application_id=invitation['id'],
            inviter=person(game['bob']),
            payer='inviter',
            status='pending',
        )
        act(game, guest, 'accept_invite', application_id=invitation['id'])
        [accepted] = told(game['bob'], 'INVITATION_ANSWERED')
        assert accepted.payload == payload(
            game,
            'INVITATION_ANSWERED',
            INDIA,
            application_id=invitation['id'],
            invitee=person(guest),
            status='accepted',
        )
        [received] = told(guest, 'INVITATION_RECEIVED')
        assert (received.payload['status'], received.is_read) == ('accepted', True)

        other = act(game, game['bob'], 'invite', user_id=shy.pk)['applications'][-1]
        act(game, shy, 'decline_invite', application_id=other['id'])
        assert told(game['bob'], 'INVITATION_ANSWERED')[-1].payload['status'] == 'declined'
        assert told(game['bob'], 'INVITATION_ANSWERED')[-1].payload['invitee'] == person(shy)


def test_a_new_leader_inherits_the_applications_that_wait(election_game):
    game = election_game
    newcomer = baker.make('users.User', username='waiting_newcomer', is_active=True)
    baker.make('wallets.Wallet', balance=100, currency=game['alice_wallet'].currency, owner=newcomer)
    with freeze_time(game['start'] + timedelta(hours=1)):
        application = act(game, newcomer, 'apply_join', tribe_id=game['us'])['applications'][-1]
        [received] = told(game['alice'], 'APPLICATION_RECEIVED')
        act(game, game['alice'], 'vote', candidate_id=game['carol'].pk)
        act(game, game['carol'], 'vote', candidate_id=game['carol'].pk)
    with freeze_time(game['start'] + timedelta(hours=2)):
        services.advance_tournament(game['tournament'].pk)
        services.advance_tournament(game['tournament'].pk)
    assert told(game['alice'], 'APPLICATION_RECEIVED') == []
    [inherited] = told(game['carol'], 'APPLICATION_RECEIVED')
    assert inherited.payload == {**received.payload, 'application_id': application['id']}
    assert inherited.payload['applicant'] == person(newcomer)


def test_a_removed_citizen_is_told_who_removed_them(election_game):
    game = election_game
    with freeze_time(game['start'] + timedelta(hours=1)):
        act(game, game['alice'], 'vote', candidate_id=game['alice'].pk)
        act(game, game['carol'], 'vote', candidate_id=game['alice'].pk)
    with freeze_time(game['start'] + timedelta(hours=2)):
        act(game, game['alice'], 'remove_member', user_id=game['carol'].pk)
        [removed] = told(game['carol'], 'MEMBER_REMOVED')
        assert removed.payload == payload(game, 'MEMBER_REMOVED', UNITED_STATES, leader=person(game['alice']))
        assert told(game['alice'], 'MEMBER_REMOVED') == []


def test_an_action_that_is_rolled_back_tells_nobody(election_game, monkeypatch, streamed):
    game = election_game
    baker.make('wallets.Wallet', balance=100, currency=game['alice_wallet'].currency, owner=game['carol'])

    def refuse(tournament):
        raise ValidationError('Refused after the notifications were written.')

    with freeze_time(APPLYING(game)):
        services.advance_tournament(game['tournament'].pk)
        before = (Notification.objects.count(), list(streamed))
        monkeypatch.setattr(services, '_conserve', refuse)
        with pytest.raises(ValidationError, match='Refused'):
            act(game, game['carol'], 'apply_join', tribe_id=game['india'])
    assert (Notification.objects.count(), streamed) == before


def test_a_failure_to_notify_never_stops_the_game(election_game, monkeypatch):
    game = election_game
    baker.make('wallets.Wallet', balance=100, currency=game['alice_wallet'].currency, owner=game['carol'])

    def fail(*args, **kwargs):
        raise RuntimeError('The notifications are broken.')

    monkeypatch.setattr(notices.Watch, '_report', fail)
    with freeze_time(APPLYING(game)):
        state = act(game, game['carol'], 'apply_join', tribe_id=game['india'])
    assert state['applications'][-1]['status'] == 'pending'
    assert told(game['bob'], 'APPLICATION_RECEIVED') == []


def test_a_sweep_that_finds_nothing_new_leaves_the_notifications_alone(country_game):
    game = country_game
    with freeze_time(game['start'] + timedelta(minutes=5)):
        services.advance_tournament(game['tournament'].pk)
        with CaptureQueriesContext(connection) as queries:
            services.advance_tournament(game['tournament'].pk)
            services.get_state(game['alice'], game['tournament'].pk)
    assert not [query['sql'] for query in queries if 'notifications_notification' in query['sql']]


# Work queues


def test_a_player_is_told_once_when_their_work_queue_runs_empty(country_game, streamed, withdrawn):
    game = country_game
    tournament, alice = game['tournament'], game['alice']
    plot = land(game)
    with freeze_time(game['start']):
        work(game, 'queue_job', kind='gather', item='wheat', hours=1, plot_id=plot['id'])
    with freeze_time(game['start'] + timedelta(minutes=30)):
        services.advance_tournament(tournament.pk)
        assert told(alice, 'QUEUE_EMPTY') == []
    with freeze_time(game['start'] + timedelta(hours=1)):
        services.advance_tournament(tournament.pk)
        services.advance_tournament(tournament.pk)
        [first] = told(alice, 'QUEUE_EMPTY')
        assert first.payload == payload(
            game,
            'QUEUE_EMPTY',
            UNITED_STATES,
            last_job={'kind': 'gather', 'item': 'wheat', 'quantity': 10},
            finished_by=None,
        )
    with freeze_time(game['start'] + timedelta(hours=2)):
        # Putting work in the queue is all the reminder asked for
        work(game, 'queue_job', kind='gather', item='wheat', hours=2, plot_id=plot['id'])
        first.refresh_from_db()
        assert first.is_read and first.payload['done'] is True
        assert streamed.count(first.pk) == 2
    with freeze_time(game['start'] + timedelta(hours=4)):
        services.advance_tournament(tournament.pk)
        # One standing reminder, however often the queue runs dry
        [second] = told(alice, 'QUEUE_EMPTY')
        assert second.pk != first.pk and not second.is_read
        assert (alice.pk, first.pk) in withdrawn
        assert second.payload['last_job']['quantity'] == 20


def test_work_a_player_stops_themselves_is_no_news_to_them(country_game):
    game = country_game
    with freeze_time(game['start']):
        job = work(game, 'queue_job', kind='gather', item='wheat', hours=1, plot_id=land(game)['id'])['jobs'][-1]
        work(game, 'cancel_job', job_id=job['id'])
    with freeze_time(game['start'] + timedelta(hours=2)):
        services.advance_tournament(game['tournament'].pk)
    assert told(game['alice'], 'QUEUE_EMPTY') == []


def test_a_builder_hears_when_another_citizen_pays_to_finish_their_last_work(country_game):
    game = country_game
    builder = add_citizen(game, 'builder')
    seed_goods(game, inventory={'timber': 40, 'stone': 20})
    with freeze_time(game['start']):
        build = work(
            game, 'queue_job', user=builder, kind='build', item='farm', plot_id=land(game)['id'], tile_x=0, tile_y=0
        )['jobs'][-1]
        work(game, 'speed_up', job_id=build['id'])
    [reminder] = told(builder, 'QUEUE_EMPTY')
    assert reminder.payload['finished_by'] == person(game['alice'])
    assert reminder.payload['last_job'] == {'kind': 'build', 'item': 'farm', 'quantity': 1}
    assert told(game['alice'], 'QUEUE_EMPTY') == []


def test_a_gatherer_is_told_when_a_full_pack_stops_their_gather(country_game):
    game = country_game
    tournament, alice = game['tournament'], game['alice']
    plot, _ = resource_plot(game, 'timber')
    seed_goods(game, inventory={'timber': 4}, personal={'stone': 94})
    with freeze_time(game['start']):
        work(game, 'queue_job', kind='gather', item='timber', hours=2, plot_id=plot['id'])
        work(game, 'queue_job', kind='craft', item='lumber', quantity=2)
    with freeze_time(game['start'] + timedelta(minutes=30)):
        services.advance_tournament(tournament.pk)
        assert told(alice, 'GATHER_STOPPED') == []
    with freeze_time(game['start'] + timedelta(minutes=37)):
        services.advance_tournament(tournament.pk)
        services.advance_tournament(tournament.pk)
        # The pack filled after 36 minutes. The lumber behind the gather is under way, so the queue is not empty.
        [stopped] = told(alice, 'GATHER_STOPPED')
        assert stopped.payload == payload(
            game,
            'GATHER_STOPPED',
            UNITED_STATES,
            gathers=[{'item': 'timber', 'gathered': 6, 'expected': 20}],
            queue_empty=False,
        )
    with freeze_time(game['start'] + timedelta(hours=1)):
        services.advance_tournament(tournament.pk)
        # The lumber finishing is the queue running empty in the ordinary way
        assert len(told(alice, 'GATHER_STOPPED')) == 1
        [reminder] = told(alice, 'QUEUE_EMPTY')
        assert reminder.payload['last_job']['item'] == 'lumber'


def test_gathers_a_full_pack_ends_one_after_another_are_one_notification_that_says_the_queue_is_empty(country_game):
    game = country_game
    tournament, alice = game['tournament'], game['alice']
    plot, _ = resource_plot(game, 'timber')
    seed_goods(game, personal={'stone': 95})
    with freeze_time(game['start']):
        work(game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'])
        work(game, 'queue_job', kind='gather', item='wheat', hours=1, plot_id=land(game)['id'])
    with freeze_time(game['start'] + timedelta(hours=3)):
        services.advance_tournament(tournament.pk)
        [stopped] = told(alice, 'GATHER_STOPPED')
        assert stopped.payload['gathers'] == [
            {'item': 'timber', 'gathered': 5, 'expected': 10},
            {'item': 'wheat', 'gathered': 0, 'expected': 10},
        ]
        assert stopped.payload['queue_empty'] is True
        # One notification says both: there is no second one about the empty queue
        assert told(alice, 'QUEUE_EMPTY') == []
        services.advance_tournament(tournament.pk)
        assert len(told(alice, 'GATHER_STOPPED')) == 1


def test_a_gatherer_who_fills_their_own_pack_is_not_told_but_one_whose_pack_is_filled_for_them_is(country_game):
    game = country_game
    alice = game['alice']
    gatherer = add_citizen(game, 'gatherer')
    baker.make('wallets.Wallet', balance=100, currency=game['alice_wallet'].currency, owner=gatherer)
    plot, _ = resource_plot(game, 'timber')
    seed_goods(game, inventory={'stone': 300}, personal={'stone': 100})
    with freeze_time(game['start']):
        # Queued with no room for it, which the game says as it happens
        work(game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'])
        assert told(alice, 'GATHER_STOPPED') == []
        work(game, 'queue_job', user=gatherer, kind='gather', item='timber', hours=1, plot_id=plot['id'])
        # Nobody can put goods into another player's pack directly. An order to buy fills it when someone sells to it.
        order = {'kind': 'buy', 'item': 'stone', 'quantity': 100, 'price': 1, 'account': 'personal'}
        listing = work(game, 'create_listing', user=gatherer, **order)['listings'][-1]
        work(game, 'fill_listing', listing_id=listing['id'], quantity=100, account='tribe')
        [stopped] = told(gatherer, 'GATHER_STOPPED')
        assert stopped.payload['gathers'] == [{'item': 'timber', 'gathered': 0, 'expected': 10}]
        assert stopped.payload['queue_empty'] is True
    with freeze_time(game['tournament'].ends_at):
        services.advance_tournament(game['tournament'].pk)
        # Nothing can be done about a full pack once the tournament is over
        assert told(gatherer, 'GATHER_STOPPED') == []


# Food


def test_a_country_is_warned_once_when_it_has_less_than_a_day_of_meals(country_game):
    game = country_game
    tournament, alice = game['tournament'], game['alice']
    seed_goods(game, inventory={'bread': 2})
    with freeze_time(game['start'] + timedelta(minutes=10)):
        services.advance_tournament(tournament.pk)
        services.advance_tournament(tournament.pk)
        [warning] = told(alice, 'FOOD_LOW')
        # One citizen eats three meals a day, so two meals last sixteen hours
        assert warning.payload == payload(game, 'FOOD_LOW', UNITED_STATES, meals=2, hours=16)
    with freeze_time(game['start'] + timedelta(minutes=20)):
        seed_goods(game, inventory={'bread': 30})
        services.advance_tournament(tournament.pk)
        # The stock recovered, but food that comes and goes is not announced every time
        seed_goods(game, inventory={'bread': 2})
        services.advance_tournament(tournament.pk)
        assert told(alice, 'FOOD_LOW') == [warning]
    with freeze_time(game['start'] + timedelta(hours=7)):
        services.advance_tournament(tournament.pk)
        assert len(told(alice, 'FOOD_LOW')) == 2
    assert told(game['bob'], 'FOOD_LOW', 'COUNTRY_HUNGRY') == []


def test_a_country_that_runs_out_of_meals_is_told_it_is_hungry(country_game):
    game = country_game
    tournament, alice = game['tournament'], game['alice']
    seed_goods(game, inventory={'bread': 0})
    with freeze_time(game['start'] + timedelta(minutes=10)):
        services.advance_tournament(tournament.pk)
        services.advance_tournament(tournament.pk)
        [hungry] = told(alice, 'COUNTRY_HUNGRY')
        assert hungry.payload == payload(game, 'COUNTRY_HUNGRY', UNITED_STATES)
        # A meal or two coming back is no news to a country that was just told it has none
        seed_goods(game, inventory={'bread': 1})
        services.advance_tournament(tournament.pk)
        assert kinds(alice).count('FOOD_LOW') == 0
        seed_goods(game, inventory={'bread': 0})
        services.advance_tournament(tournament.pk)
        assert told(alice, 'COUNTRY_HUNGRY') == [hungry]


def test_whoever_takes_the_last_meals_is_not_told_what_they_did(country_game):
    game = country_game
    citizen = add_citizen(game, 'eater')
    with freeze_time(game['start'] + timedelta(minutes=10)):
        stock = fresh(game).state['tribes'][0]['inventory']['bread']
        work(game, 'transfer_items', item='bread', quantity=stock, source='tribe', destination='personal')
    assert kinds(citizen) == ['COUNTRY_HUNGRY']
    assert told(game['alice'], 'COUNTRY_HUNGRY') == []


# The tournament ending


def test_every_citizen_is_told_a_day_before_the_tournament_ends_and_then_how_it_ended(country_game, withdrawn):
    game = country_game
    tournament, alice, bob = game['tournament'], game['alice'], game['bob']
    with freeze_time(tournament.ends_at - timedelta(hours=25)):
        work(game, 'queue_job', kind='gather', item='wheat', hours=1, plot_id=land(game)['id'])
        services.advance_tournament(tournament.pk)
        assert told(alice, 'TOURNAMENT_ENDING') == []
    with freeze_time(tournament.ends_at - timedelta(hours=24)):
        services.advance_tournament(tournament.pk)
        services.advance_tournament(tournament.pk)
        [warning] = told(alice, 'TOURNAMENT_ENDING')
        assert warning.payload == payload(
            game, 'TOURNAMENT_ENDING', UNITED_STATES, ends_at=tournament.ends_at.isoformat()
        )
        assert told(bob, 'TOURNAMENT_ENDING')[0].payload['tribe'] == INDIA
        assert told(alice, 'QUEUE_EMPTY') != []
    with freeze_time(tournament.ends_at):
        services.advance_tournament(tournament.pk)
        services.advance_tournament(tournament.pk)
    # Nobody attacked, so both countries finished level on first place
    # Alice gathered the only goods of the tournament, so she hears that she won the award for it as well
    [result] = told(alice, 'TOURNAMENT_FINISHED')
    outcome = {'rank': 1, 'score': 0, 'countries': 2, 'level': 2}
    assert result.payload == payload(game, 'TOURNAMENT_FINISHED', UNITED_STATES, **outcome, awards=['gatherer'])
    [other] = told(bob, 'TOURNAMENT_FINISHED')
    assert other.payload == payload(game, 'TOURNAMENT_FINISHED', INDIA, **outcome)
    # What asked for something that can no longer be done is gone
    for user in (alice, bob):
        assert told(user, 'TOURNAMENT_ENDING', 'QUEUE_EMPTY', 'ELECTION_OPENED', 'FOOD_LOW', 'COUNTRY_HUNGRY') == []
    assert (alice.pk, warning.pk) in withdrawn
