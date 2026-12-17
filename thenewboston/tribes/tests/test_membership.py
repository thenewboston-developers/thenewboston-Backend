"""Membership authorization, election privacy, and transactional move regressions."""

from copy import deepcopy
from datetime import timedelta

import pytest
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from model_bakery import baker
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.test import APIClient

from thenewboston.tribes import membership, services
from thenewboston.tribes.models import Activity, MoneyEntry, Tournament, TournamentParticipant
from thenewboston.wallets.models import Wallet

from .test_integrity import client_for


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
    for country in countries:
        membership.configure_elections(tournament, country, timezone.now())
    execute(membership_game, alice, 'vote', candidate_id=carol.pk)
    execute(membership_game, alice, 'join_country', tribe_id=2)
    assert membership.public_elections(countries[0], alice.pk)[0]['my_vote'] is None
    execute(membership_game, alice, 'vote', candidate_id=bob.pk)
    assert countries[1]['elections'][0]['votes'] == {str(alice.pk): bob.pk}

    execute(membership_game, alice, 'join_country', tribe_id=1)
    assert alice.pk in {member['id'] for member in countries[0]['members']}
    assert all(country['elections'][0]['votes'] == {} for country in countries)
    assert tournament.participants.filter(user=alice).count() == 1


def test_failed_move_leaves_work_membership_and_wallet_untouched(membership_game):
    tournament, _, alice, _, _, wallet = membership_game
    before = deepcopy(tournament.state)
    wallet_before = wallet.balance
    with pytest.raises(NotFound):
        execute(membership_game, alice, 'join_country', tribe_id=999)
    with pytest.raises(ValidationError, match='already belongs'):
        execute(membership_game, alice, 'join_country', tribe_id=1)
    assert tournament.state == before
    wallet.refresh_from_db()
    assert wallet.balance == wallet_before
    assert not MoneyEntry.objects.filter(tournament=tournament).exists()


def test_moving_is_free_without_a_house_and_cannot_move_another_player(membership_game):
    tournament, countries, alice, bob, carol, wallet = membership_game
    countries[1]['shelter'] = 0
    wallet_before = wallet.balance
    execute(membership_game, alice, 'join_country', tribe_id=2, user_id=carol.pk, has_asset_access=True)
    wallet.refresh_from_db()
    assert wallet.balance == wallet_before
    assert services._tribe(tournament.state, alice.pk)['id'] == 2
    assert services._tribe(tournament.state, carol.pk)['id'] == 1
    assert membership.asset_members(countries[1]) == [{'id': bob.pk, 'username': bob.username}]
    assert tournament.system_revenue == 0
    assert not MoneyEntry.objects.filter(tournament=tournament).exists()
    assert Activity.objects.filter(tournament=tournament, tribe_id=1, text__contains='moved').exists()


def test_leader_cannot_move_and_removal_blocked_during_voting(membership_game):
    tournament, countries, alice, _, carol, _ = membership_game
    with pytest.raises(ValidationError, match='successor'):
        execute(membership_game, carol, 'join_country', tribe_id=2)
    tournament.starts_at = timezone.now() + timedelta(hours=1)
    membership.configure_elections(tournament, countries[0], timezone.now())
    with pytest.raises(ValidationError, match='voting is open'):
        execute(membership_game, carol, 'remove_member', user_id=alice.pk)
    with pytest.raises(PermissionDenied):
        execute(membership_game, alice, 'remove_member', user_id=carol.pk)


def test_invitation_grants_access_without_charging_the_inviter(membership_game):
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
    assert wallet.balance == initial
    assert newcomer.pk in {member['id'] for member in membership.asset_members(countries[1])}
    assert newcomer.pk in {member['id'] for member in countries[1]['members']}
    assert TournamentParticipant.objects.filter(tournament=tournament, user=newcomer).exists()


def test_invite_search_finds_players_by_name_and_says_who_can_be_invited(membership_game):
    tournament, _, alice, bob, carol, _ = membership_game
    baker.make('users.User', username='newton', is_active=True)
    baker.make('users.User', username='newt_gone', is_active=False)
    invited = baker.make('users.User', username='ann_newt', is_active=True)
    unassigned = baker.make('users.User', username='Newbie', is_active=True)
    TournamentParticipant.objects.create(tournament=tournament, user=unassigned)
    execute(membership_game, bob, 'invite', user_id=invited.pk)

    # Names that start with what was typed come first; a leading @ and the case are ignored; inactive users are left out
    found = membership.invite_candidates(carol, tournament.pk, ' @NEW ')
    assert [(row['username'], row['eligible'], row['reason']) for row in found] == [
        ('Newbie', False, 'Already in this tournament. They can join directly.'),
        ('newton', True, None),
        ('ann_newt', False, 'Has an open invitation or application to another country.'),
    ]
    assert set(found[0]) == {'id', 'username', 'avatar', 'eligible', 'reason'}
    reasons = {
        name: membership.invite_candidates(carol, tournament.pk, name)
        for name in (alice.username, bob.username, carol.username)
    }
    assert reasons[alice.username][0]['reason'] == 'Already a citizen of US.'
    assert reasons[bob.username][0]['reason'] == ('Citizen of IN. Players can switch countries directly.')
    assert reasons[carol.username] == []  # nobody invites themselves
    assert membership.invite_candidates(bob, tournament.pk, 'ann')[0]['reason'] == (
        'Already invited. Waiting for their answer.'
    )
    assert membership.invite_candidates(carol, tournament.pk, '  ') == []


def test_invite_search_is_for_elected_leaders(membership_game):
    tournament, _, alice, _, carol, _ = membership_game
    outsider = baker.make('users.User', username='outsider', is_active=True)
    for user in (alice, outsider):
        with pytest.raises(PermissionDenied, match='elected leader'):
            membership.invite_candidates(user, tournament.pk, 'new')
    with pytest.raises(NotFound):
        membership.invite_candidates(carol, tournament.pk + 1, 'new')


# A refused request marks its transaction for rollback, so this test cannot share one with its requests
@pytest.mark.django_db(transaction=True)
def test_invite_search_endpoint(membership_game):
    tournament, _, alice, _, carol, _ = membership_game
    newcomer = baker.make('users.User', username='newton', is_active=True)
    path = '/api/tribes/invite-candidates'
    assert APIClient().get(path, {'tournament_id': tournament.pk, 'q': 'new'}).status_code == 401
    assert client_for(alice).get(path, {'tournament_id': tournament.pk, 'q': 'new'}).status_code == 403
    assert client_for(carol).get(path, {'q': 'new'}).status_code == 400
    response = client_for(carol).get(path, {'tournament_id': tournament.pk, 'q': 'new'})
    assert response.status_code == 200
    assert response.data == [
        {'id': newcomer.pk, 'username': 'newton', 'avatar': None, 'eligible': True, 'reason': None}
    ]


def test_pending_requests_carry_the_players_picture(membership_game):
    tournament, _, _, bob, _, _ = membership_game
    newcomer = baker.make('users.User', username='newcomer', is_active=True, avatar='images/avatars/newcomer.png')
    plain = baker.make('users.User', username='plain', is_active=True)
    execute(membership_game, bob, 'invite', user_id=newcomer.pk)
    execute(membership_game, bob, 'invite', user_id=plain.pk)
    execute(membership_game, bob, 'withdraw_invite', application_id=tournament.state['applications'][-1]['id'])

    pending, withdrawn = services._serialize(tournament, bob)['applications']
    assert pending['avatar'].endswith('images/avatars/newcomer.png')
    assert 'avatar' not in withdrawn
    assert services._serialize(tournament, newcomer)['applications'][0]['max_fee'] == 0
    assert 'avatar' not in tournament.state['applications'][0]  # never stored, so a new picture shows at once


def test_invitation_is_refused_for_a_player_who_cannot_take_it(membership_game):
    tournament, _, alice, bob, _, _ = membership_game
    newcomer = baker.make('users.User', username='newcomer', is_active=True)
    with pytest.raises(ValidationError, match='yourself'):
        execute(membership_game, bob, 'invite', user_id=bob.pk)
    with pytest.raises(ValidationError, match='not already in this tournament'):
        execute(membership_game, bob, 'invite', user_id=alice.pk)
    execute(membership_game, bob, 'invite', user_id=newcomer.pk)
    with pytest.raises(ValidationError, match='newcomer already has an open invitation or application'):
        execute(membership_game, bob, 'invite', user_id=newcomer.pk)


@pytest.mark.parametrize('command', ['apply_join', 'approve_join', 'reject_join', 'confirm_fee', 'cancel_application'])
def test_retired_commands_never_move_a_player_or_charge_a_fee(membership_game, command):
    tournament, _, alice, _, _, _ = membership_game
    before = deepcopy(tournament.state)
    with pytest.raises(ValidationError, match='Refresh'):
        execute(membership_game, alice, command, tribe_id=2, application_id=123)
    assert before == tournament.state
    assert not MoneyEntry.objects.filter(tournament=tournament).exists()


@pytest.mark.parametrize('payer', ['personal', 'tribe', 'inviter'])
def test_invitees_join_free_even_with_a_legacy_fee(membership_game, payer):
    tournament, countries, _, bob, _, _ = membership_game
    newcomer = baker.make('users.User', username='newcomer', is_active=True)
    execute(membership_game, bob, 'invite', user_id=newcomer.pk)
    invitation = tournament.state['applications'][-1]
    invitation.update(payer=payer, max_fee=500)
    assert services._serialize(tournament, newcomer)['applications'][0]['max_fee'] == 0
    execute(membership_game, newcomer, 'join_country', tribe_id=2)
    assert invitation['status'] == 'accepted'
    assert invitation['fee'] == 0
    assert newcomer.pk in {m['id'] for m in membership.asset_members(countries[1])}
    assert not MoneyEntry.objects.filter(tournament=tournament).exists()
    assert tournament.system_revenue == 0


def test_leader_withdraws_an_invitation(membership_game):
    tournament, _, _, bob, carol, _ = membership_game
    newcomer = baker.make('users.User', username='newcomer', is_active=True)
    execute(membership_game, bob, 'invite', user_id=newcomer.pk)
    invitation = tournament.state['applications'][-1]
    for user in (carol, newcomer):  # another country's leader, and the invited player (who declines instead)
        with pytest.raises(PermissionDenied, match='withdraw'):
            execute(membership_game, user, 'withdraw_invite', application_id=invitation['id'])
    execute(membership_game, bob, 'withdraw_invite', application_id=invitation['id'])
    assert invitation['status'] == 'withdrawn'
    assert Activity.objects.filter(tournament=tournament, text='withdrew the invitation sent to newcomer.').exists()
    with pytest.raises(ValidationError, match='resolved'):
        execute(membership_game, newcomer, 'accept_invite', application_id=invitation['id'])
    execute(membership_game, bob, 'invite', user_id=newcomer.pk)  # free to be invited again

    execute(membership_game, newcomer, 'decline_invite', application_id=tournament.state['applications'][-1]['id'])
    assert tournament.state['applications'][-1]['status'] == 'declined'
