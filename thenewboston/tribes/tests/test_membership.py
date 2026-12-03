"""Membership authorization, election privacy, and transactional move regressions."""

from copy import deepcopy
from datetime import timedelta

import pytest
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from model_bakery import baker
from rest_framework.exceptions import PermissionDenied, ValidationError

from thenewboston.tribes import membership, services
from thenewboston.tribes.models import Activity, MoneyEntry, Tournament, TournamentParticipant
from thenewboston.wallets.models import Wallet


@pytest.fixture
def membership_game(bucky_tnb_wallet, dmitry_tnb_wallet, monkeypatch):
    monkeypatch.setattr(Wallet, 'stream', lambda self: None)
    now = timezone.now()
    alice, bob = bucky_tnb_wallet.owner, dmitry_tnb_wallet.owner
    carol = baker.make('users.User', username='carol', is_active=True)
    state = services.new_state()
    countries = []
    for country_id, code, people in ((1, 'US', [alice, carol]), (2, 'IN', [bob])):
        countries.append(
            {
                'id': country_id,
                'country_code': code,
                'name': code,
                'leader_id': people[-1].pk,
                'members': [{'id': u.pk, 'username': u.username} for u in people],
                'treasury': 0,
                'inventory': {},
                'shelter': 4,
                'hungry': False,
                'elections': [],
                'starting_population': len(people),
            }
        )
    state['tribes'] = countries
    for person in (alice, bob, carol):
        services._player(state, person)
    tournament = Tournament.objects.create(
        title='Membership tests',
        max_players=100,
        status='active',
        state=state,
        starts_at=now - timedelta(days=1),
        ends_at=now + timedelta(days=6),
        currency=bucky_tnb_wallet.currency,
    )
    for person in (alice, bob, carol):
        TournamentParticipant.objects.create(tournament=tournament, user=person)
    return tournament, countries, alice, bob, carol, bucky_tnb_wallet


def execute(game, actor, action, **data):
    tournament = game[0]
    country = services._tribe(tournament.state, actor.pk, required=False)
    with transaction.atomic():
        membership.membership_action(tournament, country, actor, action, data, timezone.now())
        tournament.save()


def test_first_election_opens_during_setup_even_when_kickoff_is_a_week_away(membership_game):
    tournament, countries, alice, _, carol, _ = membership_game
    now = timezone.now()
    tournament.status = 'upcoming'
    tournament.starts_at = now + timedelta(days=7)
    tournament.ends_at = tournament.starts_at + timedelta(days=7)
    tournament.balance_settings = {'election_count': 3, 'election_seconds': 3600}
    membership.configure_elections(tournament, countries[0], now)

    first, *later = countries[0]['elections']
    assert parse_datetime(first['opens_at']) == now
    assert parse_datetime(first['closes_at']) == tournament.starts_at
    assert membership.open_election(countries[0], now) is first
    execute(membership_game, alice, 'vote', candidate_id=carol.pk)
    assert first['votes'][str(alice.pk)] == carol.pk
    for election in later:
        assert parse_datetime(election['closes_at']) - parse_datetime(election['opens_at']) == timedelta(hours=1)


def test_ballots_hidden_until_close_and_invalid_votes_discarded(membership_game):
    tournament, countries, alice, bob, carol, _ = membership_game
    now = timezone.now()
    tournament.starts_at = now + timedelta(hours=1)
    membership.configure_elections(tournament, countries[0], now)
    execute(membership_game, alice, 'vote', candidate_id=carol.pk)
    execute(membership_game, carol, 'vote', candidate_id=alice.pk)
    assert 'votes' not in membership.public_elections(countries[0], bob.pk)[0]
    assert membership.public_elections(countries[0], alice.pk)[0]['my_vote'] == carol.pk
    countries[0]['members'].remove({'id': carol.pk, 'username': carol.username})
    membership.advance_elections(tournament, tournament.starts_at)
    election = membership.public_elections(countries[0], bob.pk)[0]
    assert election['votes'] == {}  # departed voters AND candidates are excluded
    assert election['winner_id'] == alice.pk
    assert countries[0]['leader_id'] == alice.pk


def test_vote_can_change_and_tie_uses_only_tied_candidates(membership_game, monkeypatch):
    tournament, countries, alice, _, carol, _ = membership_game
    now = timezone.now()
    tournament.starts_at = now + timedelta(hours=1)
    membership.configure_elections(tournament, countries[0], now)
    execute(membership_game, alice, 'vote', candidate_id=alice.pk)
    execute(membership_game, alice, 'vote', candidate_id=carol.pk)
    execute(membership_game, carol, 'vote', candidate_id=alice.pk)
    candidates = []

    def choose(options):
        candidates.extend(options)
        return options[-1]

    monkeypatch.setattr('random.SystemRandom.choice', lambda self, options: choose(options))
    membership.advance_elections(tournament, tournament.starts_at)
    assert candidates == sorted([alice.pk, carol.pk])
    assert countries[0]['elections'][0]['votes'][str(alice.pk)] == carol.pk


def test_closed_election_keeps_the_draw_and_names_after_members_leave(membership_game, monkeypatch):
    tournament, countries, alice, _, carol, _ = membership_game
    tournament.starts_at = timezone.now() + timedelta(hours=1)
    membership.configure_elections(tournament, countries[0], timezone.now())
    execute(membership_game, alice, 'vote', candidate_id=carol.pk)
    execute(membership_game, carol, 'vote', candidate_id=alice.pk)
    monkeypatch.setattr('random.SystemRandom.choice', lambda self, options: options[0])
    membership.advance_elections(tournament, tournament.starts_at)
    winner = min(alice.pk, carol.pk)
    countries[0]['members'] = [member for member in countries[0]['members'] if member['id'] == winner]

    election = membership.public_elections(countries[0], winner)[0]
    assert (election['outcome'], election['tied'], election['winner_id']) == ('tie', [alice.pk, carol.pk], winner)
    assert election['usernames'] == {str(alice.pk): alice.username, str(carol.pk): carol.username}
    assert Activity.objects.get(tournament=tournament, tribe_id=1).text == (
        f'Election 1 closed in a tie. {election["usernames"][str(winner)]} won the random draw and was elected '
        'leader. Every ballot is now public.'
    )


def test_closing_explains_a_clear_win_and_a_draw_without_ballots(membership_game, monkeypatch):
    tournament, countries, alice, _, carol, _ = membership_game
    tournament.starts_at = timezone.now() + timedelta(hours=1)
    tournament.balance_settings = {'election_count': 2, 'election_seconds': 3600}
    membership.configure_elections(tournament, countries[0], timezone.now())
    execute(membership_game, alice, 'vote', candidate_id=carol.pk)
    execute(membership_game, carol, 'vote', candidate_id=carol.pk)
    monkeypatch.setattr('random.SystemRandom.choice', lambda self, options: options[-1])
    membership.advance_elections(tournament, tournament.ends_at)

    first, second = countries[0]['elections']
    assert (first['outcome'], first['tied'], first['winner_id']) == ('most_votes', [carol.pk], carol.pk)
    assert (second['outcome'], second['tied']) == ('no_votes', sorted([alice.pk, carol.pk]))
    drawn = second['usernames'][str(second['winner_id'])]
    assert list(Activity.objects.filter(tournament=tournament).order_by('pk').values_list('text', flat=True)) == [
        f'Election 1 closed. {carol.username} was elected leader. Every ballot is now public.',
        f'Election 2 closed. No ballots counted, so {drawn} was picked at random from the citizens.',
    ]


def test_mover_takes_their_open_ballot_with_them(membership_game):
    tournament, countries, alice, bob, carol, _ = membership_game
    tournament.starts_at = timezone.now() + timedelta(hours=1)
    membership.configure_elections(tournament, countries[0], timezone.now())
    execute(membership_game, alice, 'vote', candidate_id=carol.pk)
    execute(membership_game, alice, 'apply_join', tribe_id=2, payer='personal')
    execute(membership_game, bob, 'approve_join', application_id=tournament.state['applications'][-1]['id'])
    assert membership.public_elections(countries[0], alice.pk)[0]['my_vote'] is None

    execute(membership_game, alice, 'apply_join', tribe_id=1, payer='personal')
    execute(membership_game, carol, 'approve_join', application_id=tournament.state['applications'][-1]['id'])
    assert alice.pk in {member['id'] for member in countries[0]['members']}
    assert countries[0]['elections'][0]['votes'] == {}


def test_failed_move_leaves_work_membership_and_wallet_untouched(membership_game):
    tournament, countries, alice, bob, _, wallet = membership_game
    execute(membership_game, alice, 'apply_join', tribe_id=2, payer='personal')
    application = tournament.state['applications'][-1]
    countries[1]['shelter'] = 1
    before = deepcopy(tournament.state)
    wallet_before = wallet.balance
    with pytest.raises(ValidationError, match='shelter'):
        execute(membership_game, bob, 'approve_join', application_id=application['id'])
    assert tournament.state == before
    wallet.refresh_from_db()
    assert wallet.balance == wallet_before
    assert not MoneyEntry.objects.filter(tournament=tournament).exists()


def test_move_fee_and_receipt_and_country_permissions(membership_game):
    tournament, _, alice, bob, _, wallet = membership_game
    execute(membership_game, alice, 'apply_join', tribe_id=2, payer='personal')
    application = tournament.state['applications'][-1]
    wallet_before = wallet.balance
    execute(membership_game, bob, 'approve_join', application_id=application['id'])
    wallet.refresh_from_db()
    assert wallet.balance == wallet_before - 20
    assert services._tribe(tournament.state, alice.pk)['id'] == 2
    assert tournament.system_revenue == 20
    assert MoneyEntry.objects.get(tournament=tournament).amount == 20
    assert Activity.objects.filter(tournament=tournament, tribe_id=1, text__contains='moved').exists()
    with pytest.raises(ValidationError, match='resolved'):
        execute(membership_game, bob, 'approve_join', application_id=application['id'])


def test_country_funding_and_single_application(membership_game):
    tournament, countries, alice, bob, _, _ = membership_game
    execute(membership_game, alice, 'apply_join', tribe_id=2, payer='tribe')
    with pytest.raises(ValidationError, match='existing application'):
        execute(membership_game, alice, 'apply_join', tribe_id=2, payer='personal')
    application = tournament.state['applications'][-1]
    with pytest.raises(ValidationError, match='destination treasury'):
        execute(membership_game, bob, 'approve_join', application_id=application['id'])
    countries[1]['treasury'] = 20
    execute(membership_game, bob, 'approve_join', application_id=application['id'])
    assert countries[1]['treasury'] == 0
    assert tournament.system_revenue == 20
    assert not MoneyEntry.objects.filter(tournament=tournament).exists()


def test_leader_cannot_move_and_removal_blocked_during_voting(membership_game):
    tournament, countries, alice, _, carol, _ = membership_game
    with pytest.raises(ValidationError, match='successor'):
        execute(membership_game, carol, 'apply_join', tribe_id=2, payer='personal')
    tournament.starts_at = timezone.now() + timedelta(hours=1)
    membership.configure_elections(tournament, countries[0], timezone.now())
    with pytest.raises(ValidationError, match='voting is open'):
        execute(membership_game, carol, 'remove_member', user_id=alice.pk)
    with pytest.raises(PermissionDenied):
        execute(membership_game, alice, 'remove_member', user_id=carol.pk)


def test_inviter_pays_only_after_invitee_accepts(membership_game):
    tournament, countries, _, bob, _, _ = membership_game
    newcomer = baker.make('users.User', username='newcomer', is_active=True)
    wallet = Wallet.objects.get(owner=bob, currency=tournament.currency)
    initial = wallet.balance
    execute(membership_game, bob, 'invite', user_id=newcomer.pk, payer='inviter')
    application = tournament.state['applications'][-1]
    wallet.refresh_from_db()
    assert wallet.balance == initial
    with pytest.raises(PermissionDenied):
        execute(membership_game, bob, 'accept_invite', application_id=application['id'])
    execute(membership_game, newcomer, 'accept_invite', application_id=application['id'])
    wallet.refresh_from_db()
    assert wallet.balance == initial - 20
    assert newcomer.pk in {member['id'] for member in countries[1]['members']}
    assert TournamentParticipant.objects.filter(tournament=tournament, user=newcomer).exists()
