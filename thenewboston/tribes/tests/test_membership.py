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
    with pytest.raises(ValidationError, match='needs a free house'):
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


def test_an_application_sent_asking_the_treasury_to_pay_is_still_paid_that_way(membership_game):
    tournament, countries, alice, bob, _, _ = membership_game
    execute(membership_game, alice, 'apply_join', tribe_id=2)
    with pytest.raises(ValidationError, match='existing application'):
        execute(membership_game, alice, 'apply_join', tribe_id=2, payer='personal')
    application = tournament.state['applications'][-1]
    # Sent before every applicant paid their own fee, when one could ask the treasury to pay
    application['payer'] = 'tribe'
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
        ('Newbie', False, 'Already in this tournament. They can apply to join instead.'),
        ('newton', True, None),
        ('ann_newt', False, 'Has an open invitation or application to another country.'),
    ]
    assert set(found[0]) == {'id', 'username', 'avatar', 'eligible', 'reason'}
    reasons = {
        name: membership.invite_candidates(carol, tournament.pk, name)
        for name in (alice.username, bob.username, carol.username)
    }
    assert reasons[alice.username][0]['reason'] == 'Already a citizen of US.'
    assert reasons[bob.username][0]['reason'] == (
        'Citizen of IN. Players already in this tournament apply to move instead.'
    )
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
    assert services._serialize(tournament, newcomer)['applications'][0]['max_fee'] == 20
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


def test_fee_agreed_when_applying_is_the_most_that_is_charged(membership_game):
    tournament, countries, alice, bob, _, wallet = membership_game
    with pytest.raises(ValidationError, match='now 20 TNB, not 10 TNB'):
        execute(membership_game, alice, 'apply_join', tribe_id=2, payer='personal', max_fee=10)
    execute(membership_game, alice, 'apply_join', tribe_id=2, payer='personal', max_fee=20)
    application = tournament.state['applications'][-1]
    assert application['max_fee'] == 20
    # Somebody else becomes a citizen first, so the fee doubles while the application waits
    countries[1]['members'].append({'id': 999999, 'username': 'earlier'})
    before = deepcopy(tournament.state)
    balance = wallet.balance

    # The leader approving cannot agree to more of the applicant's money, whatever they send
    with pytest.raises(ValidationError, match='risen to 40 TNB, above the 20 TNB that was agreed'):
        execute(membership_game, bob, 'approve_join', application_id=application['id'], max_fee=40)
    with pytest.raises(PermissionDenied, match='Only whoever pays'):
        execute(membership_game, bob, 'confirm_fee', application_id=application['id'], max_fee=40)
    with pytest.raises(ValidationError, match='now 40 TNB, not 20 TNB'):
        execute(membership_game, alice, 'confirm_fee', application_id=application['id'], max_fee=20)
    with pytest.raises(ValidationError, match='max_fee is required'):
        execute(membership_game, alice, 'confirm_fee', application_id=application['id'])
    assert tournament.state == before
    wallet.refresh_from_db()
    assert wallet.balance == balance

    execute(membership_game, alice, 'confirm_fee', application_id=application['id'], max_fee=40)
    assert application['max_fee'] == 40
    assert Activity.objects.filter(tournament=tournament, tribe_id=2, text__contains='up to 40 TNB').exists()
    execute(membership_game, bob, 'approve_join', application_id=application['id'])
    wallet.refresh_from_db()
    assert wallet.balance == balance - 40
    assert application['fee'] == 40


def test_fee_that_fell_is_charged_without_asking_again(membership_game):
    tournament, countries, alice, bob, _, wallet = membership_game
    countries[1]['members'].append({'id': 999999, 'username': 'leaving'})
    execute(membership_game, alice, 'apply_join', tribe_id=2, payer='personal')
    application = tournament.state['applications'][-1]
    assert application['max_fee'] == 40  # the fee at that moment, when the player sends none
    countries[1]['members'].pop()
    balance = wallet.balance
    execute(membership_game, bob, 'approve_join', application_id=application['id'])
    wallet.refresh_from_db()
    assert wallet.balance == balance - 20


def test_invited_player_never_pays(membership_game):
    tournament, countries, _, bob, _, _ = membership_game
    newcomer = baker.make('users.User', username='newcomer', is_active=True)
    wallet = baker.make('wallets.Wallet', balance=100, currency=tournament.currency, owner=newcomer)
    countries[1]['treasury'] = 100
    before = deepcopy(tournament.state)
    with pytest.raises(ValidationError, match='never pays the fee'):
        execute(membership_game, bob, 'invite', user_id=newcomer.pk, payer='personal')
    assert tournament.state == before

    # The country pays unless the leader says they pay themself
    execute(membership_game, bob, 'invite', user_id=newcomer.pk)
    application = tournament.state['applications'][-1]
    assert application['payer'] == 'tribe'
    execute(membership_game, newcomer, 'accept_invite', application_id=application['id'], max_fee=20)
    wallet.refresh_from_db()
    assert (wallet.balance, countries[1]['treasury']) == (100, 80)
    assert Activity.objects.filter(
        tournament=tournament, text='joined IN. The treasury paid the 20 TNB immigration fee.'
    ).exists()


@pytest.mark.parametrize('payer', ['inviter', 'tribe'])
def test_invitation_keeps_the_fee_it_was_sent_at(membership_game, payer):
    tournament, countries, _, bob, _, _ = membership_game
    first = baker.make('users.User', username='first', is_active=True)
    second = baker.make('users.User', username='second', is_active=True)
    countries[1]['treasury'] = 100
    wallet = Wallet.objects.get(owner=bob, currency=tournament.currency)
    for invited in (first, second):
        execute(membership_game, bob, 'invite', user_id=invited.pk, payer=payer, max_fee=20)
    one, two = tournament.state['applications'][-2:]

    # The first to accept makes the country bigger. The second is not held up and costs what bob was shown.
    execute(membership_game, first, 'accept_invite', application_id=one['id'])
    assert membership.immigration_fee(countries[1]) == 40
    before = deepcopy(tournament.state)
    for user in (bob, second):  # nobody raises the fee of an invitation, so a page left open cannot charge more
        with pytest.raises(ValidationError, match='keeps the fee it was sent at'):
            execute(membership_game, user, 'confirm_fee', application_id=two['id'], max_fee=40)
    assert tournament.state == before
    execute(membership_game, second, 'accept_invite', application_id=two['id'], max_fee=40)
    wallet.refresh_from_db()
    assert (wallet.balance, countries[1]['treasury']) == ((960, 100) if payer == 'inviter' else (1000, 60))
    assert (one['fee'], two['fee']) == (20, 20)
    assert tournament.system_revenue == 40


def test_invitation_costs_less_when_the_fee_fell(membership_game):
    tournament, countries, alice, bob, carol, _ = membership_game
    newcomer = baker.make('users.User', username='newcomer', is_active=True)
    countries[0]['treasury'] = 100
    execute(membership_game, carol, 'invite', user_id=newcomer.pk)
    application = tournament.state['applications'][-1]
    assert application['max_fee'] == 40
    execute(membership_game, carol, 'remove_member', user_id=alice.pk)
    execute(membership_game, newcomer, 'accept_invite', application_id=application['id'])
    assert (countries[0]['treasury'], application['fee']) == (80, 20)


def test_leader_withdraws_an_invitation(membership_game):
    tournament, _, alice, bob, carol, _ = membership_game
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

    execute(membership_game, alice, 'apply_join', tribe_id=2)
    with pytest.raises(ValidationError, match='Only an invitation'):
        execute(membership_game, bob, 'withdraw_invite', application_id=tournament.state['applications'][-1]['id'])


def test_applying_with_too_little_in_the_wallet_is_refused_at_once(membership_game):
    tournament, _, _, bob, _, _ = membership_game
    broke = baker.make('users.User', username='broke', is_active=True)
    with pytest.raises(ValidationError, match='Joining IN costs 20 TNB and your wallet holds 0 TNB'):
        execute(membership_game, broke, 'apply_join', tribe_id=2, payer='personal')
    assert tournament.state['applications'] == []
    assert not Activity.objects.filter(tournament=tournament, text__contains='applied').exists()

    # Nor can the country be asked to pay instead: whoever applies pays
    with pytest.raises(ValidationError, match='pays the fee from their own wallet'):
        execute(membership_game, broke, 'apply_join', tribe_id=2, payer='tribe')
    assert tournament.state['applications'] == []

    baker.make('wallets.Wallet', balance=20, currency=tournament.currency, owner=broke)
    execute(membership_game, broke, 'apply_join', tribe_id=2)
    application = tournament.state['applications'][-1]
    assert application['payer'] == 'personal'
    assert parse_datetime(application['created_at']) <= timezone.now()
    assert services._serialize(tournament, bob)['applications'][0]['can_pay'] is True


def test_leader_learns_an_applicant_can_no_longer_pay_and_cannot_pay_for_them(membership_game):
    tournament, countries, alice, bob, _, wallet = membership_game
    execute(membership_game, alice, 'apply_join', tribe_id=2, payer='personal')
    application = tournament.state['applications'][-1]
    assert services._serialize(tournament, bob)['applications'][0]['can_pay'] is True
    # Only the destination's leader is told, and the answer is never stored
    assert 'can_pay' not in services._serialize(tournament, alice)['applications'][0]
    assert 'can_pay' not in application

    Wallet.objects.filter(pk=wallet.pk).update(balance=5)
    countries[1]['treasury'] = 30
    assert services._serialize(tournament, bob)['applications'][0]['can_pay'] is False
    before = deepcopy(tournament.state)
    with pytest.raises(ValidationError, match='payer wallet'):
        execute(membership_game, bob, 'approve_join', application_id=application['id'])
    # The treasury cannot take the fee on: whoever applied pays it
    with pytest.raises(ValidationError, match='pays the fee from their own wallet'):
        execute(membership_game, bob, 'approve_join', application_id=application['id'], payer='tribe', max_fee=20)
    assert tournament.state == before

    Wallet.objects.filter(pk=wallet.pk).update(balance=25)
    execute(membership_game, bob, 'approve_join', application_id=application['id'], payer='personal')
    assert countries[1]['treasury'] == 30
    assert services._tribe(tournament.state, alice.pk)['id'] == 2
    assert application['payer'] == 'personal'
    wallet.refresh_from_db()
    assert wallet.balance == 5
    assert Activity.objects.filter(tournament=tournament, text__contains='paid the 20 TNB immigration fee').exists()


def test_invitation_that_named_the_invited_players_wallet_is_paid_by_the_country(membership_game):
    tournament, countries, _, bob, _, _ = membership_game
    newcomer = baker.make('users.User', username='newcomer', is_active=True)
    wallet = baker.make('wallets.Wallet', balance=100, currency=tournament.currency, owner=newcomer)
    execute(membership_game, bob, 'invite', user_id=newcomer.pk)
    application = tournament.state['applications'][-1]
    # Sent while a leader could still choose the invited player's wallet
    application['payer'] = 'personal'
    for viewer in (bob, newcomer):
        assert services._serialize(tournament, viewer)['applications'][0]['payer'] == 'tribe'
    assert membership.fee_payer_id(application, countries[1]) == bob.pk

    with pytest.raises(ValidationError, match='destination treasury'):
        execute(membership_game, newcomer, 'accept_invite', application_id=application['id'], max_fee=20)
    countries[1]['treasury'] = 100
    execute(membership_game, newcomer, 'accept_invite', application_id=application['id'])
    wallet.refresh_from_db()
    assert (wallet.balance, countries[1]['treasury'], application['payer']) == (100, 80, 'tribe')
