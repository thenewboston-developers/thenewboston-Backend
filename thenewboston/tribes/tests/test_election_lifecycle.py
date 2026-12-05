"""Election and membership boundaries through the real action transaction lifecycle."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from freezegun import freeze_time
from model_bakery import baker
from rest_framework.exceptions import PermissionDenied, ValidationError

from thenewboston.tribes import services
from thenewboston.tribes.accounting_models import TribesControl
from thenewboston.tribes.models import TournamentParticipant
from thenewboston.wallets.models import Wallet

pytestmark = pytest.mark.django_db(transaction=True)


def act(game, user, action, **data):
    return services.perform_action(
        user,
        {
            'action': action,
            'tournament_id': game['tournament'].pk,
            'request_id': str(uuid4()),
            **data,
        },
    )


def country(state, country_id):
    return next(row for row in state['tribes'] if row['id'] == country_id)


@pytest.fixture
def election_game(bucky_tnb_wallet, dmitry_tnb_wallet, monkeypatch):
    monkeypatch.setattr(Wallet, 'stream', lambda self: None)
    TribesControl.objects.update_or_create(
        pk=1, defaults={'writes_enabled': True, 'processing_enabled': True, 'transition_completed': True}
    )
    alice, bob = bucky_tnb_wallet.owner, dmitry_tnb_wallet.owner
    carol = baker.make('users.User', username='election_carol', is_active=True)
    admin = baker.make('users.User', is_staff=True, is_superuser=True)
    with freeze_time('2026-12-10 12:00:00'):
        start = timezone.now() + timedelta(hours=1)
        tournament = services.create_tournament(
            title='Election lifecycle',
            starts_at=start,
            ends_at=start + timedelta(hours=6),
            max_players=12,
            actor=admin,
            balance_settings={'election_count': 3, 'election_seconds': 3600},
        )
        countries = {}
        for code, members in [('US', [alice, carol]), ('IN', [bob])]:
            tournament = services.create_country(tournament.pk, country_code=code, actor=admin)
            country_id = tournament.state['tribes'][-1]['id']
            countries[code] = country_id
            for user in members:
                services.add_participant(tournament.pk, user.pk, actor=admin)
                services.assign_participant(tournament.pk, user.pk, country_id, actor=admin)
        game = {
            'tournament': tournament,
            'alice': alice,
            'bob': bob,
            'carol': carol,
            'alice_wallet': bucky_tnb_wallet,
            'us': countries['US'],
            'india': countries['IN'],
            'start': start,
        }
        act(game, alice, 'vote', candidate_id=alice.pk)
        act(game, carol, 'vote', candidate_id=alice.pk)
        act(game, bob, 'vote', candidate_id=bob.pk)
    with freeze_time(start):
        state = services.get_state(alice, tournament.pk)
        assert state['tournament']['status'] == 'active'
        assert country(state, game['us'])['leader_id'] == alice.pk
        assert country(state, game['india'])['leader_id'] == bob.pk
        yield game


def build_indian_house(game):
    """Provide immigration capacity through ordinary purchases and construction."""
    state = services.get_state(game['bob'], game['tournament'].pk)
    for item in ('timber', 'stone'):
        listing = next(row for row in state['listings'] if row['item'] == item and row['user_id'] is None)
        state = act(game, game['bob'], 'fill_listing', listing_id=listing['id'], quantity=20, account='personal')
    for plot in state['plots']:
        if plot['tribe_id'] != game['india'] or plot['terrain'] != 'land':
            continue
        detail = services.get_plot(game['bob'], game['tournament'].pk, plot['id'])
        terrain = {(tile['x'], tile['y']): tile['terrain'] for tile in detail['tiles']}
        for y in range(15):
            for x in range(15):
                if all(
                    terrain[(x + dx, y + dy)] in ('grass', 'forest', 'wilderness', 'frozen')
                    for dx in range(2)
                    for dy in range(2)
                ):
                    act(
                        game,
                        game['bob'],
                        'queue_job',
                        kind='build',
                        item='house',
                        plot_id=plot['id'],
                        tile_x=x,
                        tile_y=y,
                        source='personal',
                    )
                    return
    raise AssertionError('India must have a non-mineral house footprint.')


def test_mid_election_joiner_can_cast_a_counted_private_ballot(election_game):
    game = election_game
    newcomer = baker.make('users.User', username='mid_election_joiner', is_active=True)
    build_indian_house(game)
    with freeze_time(game['start'] + timedelta(hours=1, minutes=30)):
        with pytest.raises(PermissionDenied, match='Join a country before voting'):
            act(game, newcomer, 'vote', candidate_id=game['bob'].pk)
        invitation = act(game, game['bob'], 'invite', user_id=newcomer.pk, payer='inviter')['applications'][-1]
        joined = act(game, newcomer, 'accept_invite', application_id=invitation['id'])
        assert joined['viewer']['tribe_id'] == game['india']
        assert TournamentParticipant.objects.filter(tournament=game['tournament'], user=newcomer).exists()
        private = act(game, newcomer, 'vote', candidate_id=newcomer.pk)
        ballot = country(private, game['india'])['elections'][1]
        assert ballot['my_vote'] == newcomer.pk
        assert ballot['closed'] is False
        assert 'votes' not in ballot
        leader_view = act(game, game['bob'], 'vote', candidate_id=newcomer.pk)
        assert 'votes' not in country(leader_view, game['india'])['elections'][1]
    with freeze_time(game['start'] + timedelta(hours=2)):
        final = country(services.get_state(newcomer, game['tournament'].pk), game['india'])
    assert final['leader_id'] == newcomer.pk
    assert final['elections'][1]['votes'] == {str(game['bob'].pk): newcomer.pk, str(newcomer.pk): newcomer.pk}
    assert final['elections'][1]['outcome'] == 'most_votes'
    assert final['elections'][1]['usernames'][str(newcomer.pk)] == newcomer.username


def test_later_election_replaces_leader_without_changing_previous_result(election_game):
    game = election_game
    initial = country(services.get_state(game['alice'], game['tournament'].pk), game['us'])['elections'][0]
    with freeze_time(game['start'] + timedelta(hours=1)):
        act(game, game['alice'], 'vote', candidate_id=game['carol'].pk)
        state = act(game, game['carol'], 'vote', candidate_id=game['carol'].pk)
        assert country(state, game['us'])['leader_id'] == game['alice'].pk
    with freeze_time(game['start'] + timedelta(hours=2)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        own = country(state, game['us'])
        assert own['leader_id'] == game['carol'].pk
        assert own['elections'][0] == initial
        assert own['elections'][1]['winner_id'] == game['carol'].pk
        assert own['elections'][1]['votes'] == {
            str(game['alice'].pk): game['carol'].pk,
            str(game['carol'].pk): game['carol'].pk,
        }
        newcomer = baker.make('users.User', username='successor_invitee', is_active=True)
        with pytest.raises(PermissionDenied, match='elected leader'):
            act(game, game['alice'], 'invite', user_id=newcomer.pk)
        invited = act(game, game['carol'], 'invite', user_id=newcomer.pk)
        assert invited['applications'][-1]['inviter_id'] == game['carol'].pk


def test_removal_opens_after_voting_closes_and_keeps_the_counted_ballot(election_game):
    game = election_game
    with freeze_time(game['start'] + timedelta(hours=1)):
        act(game, game['alice'], 'vote', candidate_id=game['alice'].pk)
        act(game, game['carol'], 'vote', candidate_id=game['alice'].pk)
        with pytest.raises(ValidationError, match='voting is open'):
            act(game, game['alice'], 'remove_member', user_id=game['carol'].pk)
        before_close = country(services.get_state(game['alice'], game['tournament'].pk), game['us'])
        assert game['carol'].pk in {member['id'] for member in before_close['members']}
    with freeze_time(game['start'] + timedelta(hours=2)):
        state = act(game, game['alice'], 'remove_member', user_id=game['carol'].pk)
        own = country(state, game['us'])
        assert own['leader_id'] == game['alice'].pk
        assert [member['id'] for member in own['members']] == [game['alice'].pk]
        assert own['elections'][1]['closed'] is True
        assert own['elections'][1]['votes'][str(game['carol'].pk)] == game['alice'].pk
        assert own['elections'][1]['usernames'][str(game['carol'].pk)] == game['carol'].username
        removed = services.get_state(game['carol'], game['tournament'].pk)
        assert removed['viewer']['tribe_id'] is None
        assert removed['viewer']['is_participant'] is True
    with freeze_time(game['start'] + timedelta(hours=3)):
        with pytest.raises(PermissionDenied, match='Join a country before voting'):
            act(game, game['carol'], 'vote', candidate_id=game['alice'].pk)


def test_former_leader_can_move_after_successor_is_elected(election_game):
    game = election_game
    build_indian_house(game)
    with pytest.raises(ValidationError, match='successor'):
        act(game, game['alice'], 'apply_join', tribe_id=game['india'], payer='personal')
    with freeze_time(game['start'] + timedelta(hours=1)):
        act(game, game['alice'], 'vote', candidate_id=game['carol'].pk)
        act(game, game['carol'], 'vote', candidate_id=game['carol'].pk)
    with freeze_time(game['start'] + timedelta(hours=2)):
        pending = act(game, game['alice'], 'apply_join', tribe_id=game['india'], payer='personal')
        assert pending['viewer']['tribe_id'] == game['us']
        application = pending['applications'][-1]
        act(game, game['bob'], 'approve_join', application_id=application['id'])
        moved = services.get_state(game['alice'], game['tournament'].pk)
        assert moved['viewer']['tribe_id'] == game['india']
        old = country(moved, game['us'])
        assert old['leader_id'] == game['carol'].pk
        assert [member['id'] for member in old['members']] == [game['carol'].pk]
        assert old['elections'][0]['winner_id'] == game['alice'].pk
        assert old['elections'][1]['votes'][str(game['alice'].pk)] == game['carol'].pk
        assert country(moved, game['india'])['leader_id'] == game['bob'].pk
        assert next(row for row in moved['applications'] if row['id'] == application['id'])['status'] == 'accepted'
        assert TournamentParticipant.objects.filter(tournament=game['tournament'], user=game['alice']).count() == 1
        game['alice_wallet'].refresh_from_db()
        assert game['alice_wallet'].balance == 980
