"""Settlement escrow, shared market budgets, and fair resource access at tournament start."""

from collections import Counter
from datetime import timedelta
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from freezegun import freeze_time
from model_bakery import baker

from thenewboston.tribes.balance import resolve_balance
from thenewboston.tribes.management.commands.verify_tribes import verify_tournament
from thenewboston.tribes.models import TournamentParticipant
from thenewboston.tribes.rules import LAND, distance
from thenewboston.wallets.models import Wallet

from .test_integrity import action, client_for, snapshot
from .test_races import post_as, race

pytestmark = pytest.mark.django_db(transaction=True)


def own_tribe(game, state):
    return next(tribe for tribe in state['tribes'] if tribe['id'] == game['alice_tribe'])


def stock(game, **items):
    tournament = game['tournament']
    tournament.refresh_from_db()
    own_tribe(game, tournament.state)['inventory'].update(items)
    tournament.save(update_fields=['state'])


def frontier(game):
    state = snapshot(game['alice'], game['tournament'])
    owned = [plot for plot in state['plots'] if plot['tribe_id'] == game['alice_tribe']]
    return [plot for plot in state['plots'] if plot['tribe_id'] is None and any(distance(p, plot) == 1 for p in owned)]


def prepare_settlement(game):
    stock(game, lumber=60, stone=60, bread=30)
    action(game['alice'], game['tournament'], 'treasury_deposit', amount=400)
    return frontier(game)


def add_teammate(game):
    """Seed a second enrolled member so simultaneous personal/treasury requests exercise one tribe lock."""
    user = baker.make('users.User')
    tournament = game['tournament']
    TournamentParticipant.objects.create(tournament=tournament, user=user)
    tournament.refresh_from_db()
    own_tribe(game, tournament.state)['members'].append({'id': user.pk, 'username': user.username})
    tournament.state['players'][str(user.pk)] = {
        'id': user.pk,
        'username': user.username,
        'inventory': {},
        'production': {},
        'experience': {},
    }
    tournament.save(update_fields=['state'])
    baker.make(Wallet, owner=user, currency=game['alice_wallet'].currency, balance=1000)
    return user, client_for(user)


def test_each_tribe_starts_with_equal_connected_shared_resources(active_game):
    state = snapshot(active_game['alice'], active_game['tournament'])
    for tribe in state['tribes']:
        plots = [plot for plot in state['plots'] if plot['tribe_id'] == tribe['id']]
        assert Counter(plot['terrain'] for plot in plots) == Counter(LAND.keys())
        reached = {plots[0]['id']}
        for _ in plots:
            reached.update(
                plot['id'] for plot in plots if any(p['id'] in reached and distance(p, plot) == 1 for p in plots)
            )
        assert reached == {plot['id'] for plot in plots}
    user, teammate = add_teammate(active_game)
    for terrain in LAND:
        plot = next(
            p for p in state['plots'] if p['tribe_id'] == active_game['alice_tribe'] and p['terrain'] == terrain
        )
        state = action(teammate, active_game['tournament'], 'queue', kind='gather', plot_id=plot['id'], hours=1)
    jobs = snapshot(active_game['alice'], active_game['tournament'])['jobs']
    assert len([job for job in jobs if job['user_id'] == user.pk]) == 6
    assert [job['start_at'] for job in jobs] == sorted(job['start_at'] for job in jobs)
    assert all(job['quantity'] == 10 and job['end_at'] > job['start_at'] for job in jobs)
    assert not snapshot(active_game['bob'], active_game['tournament'])['jobs']
    assert not snapshot(client_for(), active_game['tournament'])['jobs']


@pytest.mark.parametrize(
    'overrides',
    [
        {'unknown': 1},
        {'land_costs': {'lumber': 0}},
        {'settlement_seconds': True},
        {'settlement_seconds': 86401},
        {'starting_territory': ['plains']},
        {'market_allowances': {'timber': {'capacity': -1}}},
        {'market_allowances': {'timber': {'refill_per_hour': 0}}},
    ],
)
def test_balance_rejects_invalid_or_unplayable_configuration(overrides):
    with pytest.raises(ValidationError):
        resolve_balance(overrides)


def test_settlement_waits_in_worker_queue_and_owns_nothing_until_finished(active_game):
    game = active_game
    tournament = game['tournament']
    now = timezone.now()
    with freeze_time(now):
        target = prepare_settlement(game)[0]
        state = snapshot(game['alice'], tournament)
        home = next(p for p in state['plots'] if p['tribe_id'] == game['alice_tribe'])
        action(game['alice'], tournament, 'queue', kind='gather', plot_id=home['id'], hours=1)
        request_id = uuid4()
        state = action(game['alice'], tournament, 'purchase_land', plot_id=target['id'], request_id=request_id)
        retry = action(game['alice'], tournament, 'purchase_land', plot_id=target['id'], request_id=request_id)
        job = next(j for j in state['jobs'] if j['kind'] == 'settle')
        assert parse_datetime(job['start_at']) == now + timedelta(hours=1)
        assert parse_datetime(job['end_at']) == now + timedelta(hours=3)
        assert own_tribe(game, retry)['treasury'] == 300
        assert own_tribe(game, retry)['inventory'] == {'lumber': 40, 'stone': 40, 'bread': 20}
        action(game['alice'], tournament, 'queue', kind='gather', plot_id=target['id'], hours=1, expected=400)
        action(game['alice'], tournament, 'queue', kind='build', item='workshop', plot_id=target['id'], expected=400)
        action(game['alice'], tournament, 'purchase_land', plot_id=frontier(game)[1]['id'], expected=400)
        tournament.refresh_from_db()
        assert tournament.system_revenue == 0
        verify_tournament(tournament)
    with freeze_time(now + timedelta(hours=3) - timedelta(microseconds=1)):
        plot = next(p for p in snapshot(game['alice'], tournament)['plots'] if p['id'] == target['id'])
        assert plot['tribe_id'] is None and plot['claim'] is not None
    with freeze_time(now + timedelta(hours=3)):
        state = snapshot(game['alice'], tournament)
        plot = next(p for p in state['plots'] if p['id'] == target['id'])
        assert plot['tribe_id'] == game['alice_tribe'] and plot['claim'] is None
        tournament.refresh_from_db()
        assert tournament.system_revenue == 100
        assert state['viewer']['production'].get('land', 0) == 0
        verify_tournament(tournament)
        action(game['alice'], tournament, 'queue', kind='gather', plot_id=target['id'], hours=1)


def test_cancel_releases_plot_and_refunds_exact_reserved_cost_even_after_rule_change(active_game):
    game = active_game
    tournament = game['tournament']
    target = prepare_settlement(game)[0]
    state = action(game['alice'], tournament, 'purchase_land', plot_id=target['id'])
    job = next(j for j in state['jobs'] if j['kind'] == 'settle')
    tournament.refresh_from_db()
    tournament.balance_settings = {'land_costs': {'tnb': 500, 'lumber': 99}, 'settlement_seconds': 10}
    tournament.save(update_fields=['balance_settings'])
    state = action(game['alice'], tournament, 'cancel_job', job_id=job['id'])
    assert own_tribe(game, state)['treasury'] == 400
    assert own_tribe(game, state)['inventory'] == {'lumber': 60, 'stone': 60, 'bread': 30}
    assert next(p for p in state['plots'] if p['id'] == target['id'])['claim'] is None
    action(game['alice'], tournament, 'cancel_job', job_id=job['id'], expected=400)
    tournament.refresh_from_db()
    verify_tournament(tournament)


def test_settlement_rejection_keeps_costs_and_reservation_unchanged(active_game):
    game = active_game
    target = prepare_settlement(game)[0]
    stock(game, bread=0)
    before = snapshot(game['alice'], game['tournament'])
    action(game['alice'], game['tournament'], 'purchase_land', plot_id=target['id'], expected=400)
    after = snapshot(game['alice'], game['tournament'])
    assert own_tribe(game, before) == own_tribe(game, after)
    assert before['jobs'] == after['jobs']
    assert not next(p for p in after['plots'] if p['id'] == target['id'])['claim']


def test_simultaneous_teammate_claims_allow_only_one_reservation(active_game):
    game = active_game
    teammate, _ = add_teammate(game)
    targets = prepare_settlement(game)
    results = race(
        *[
            lambda user=user, plot=plot: post_as(user, game['tournament'], 'purchase_land', plot_id=plot['id'])
            for user, plot in zip((game['alice_wallet'].owner, teammate), targets)
        ]
    )
    assert sorted(status for status, _ in results) == [200, 400]
    state = snapshot(game['alice'], game['tournament'])
    assert len([job for job in state['jobs'] if job['kind'] == 'settle']) == 1
    assert own_tribe(game, state)['treasury'] == 300


def test_market_allowance_shared_by_members_and_accounts_and_not_public(active_game):
    game = active_game
    _, teammate = add_teammate(game)
    tournament = game['tournament']
    with freeze_time(timezone.now()):
        state = action(game['alice'], tournament, 'treasury_deposit', amount=300)
        listing = next(row for row in state['listings'] if row['item'] == 'timber')
        action(game['alice'], tournament, 'fill_listing', listing_id=listing['id'], quantity=60, account='personal')
        state = action(teammate, tournament, 'fill_listing', listing_id=listing['id'], quantity=40, account='tribe')
        assert state['market_allowances']['timber']['available'] == 0
        action(game['alice'], tournament, 'fill_listing', listing_id=listing['id'], quantity=1, expected=400)
        assert snapshot(game['bob'], tournament)['market_allowances']['timber']['available'] == 100
        assert snapshot(client_for(), tournament)['market_allowances'] is None
        assert all('market_allowances' not in tribe for tribe in state['tribes'])


def test_allowance_refills_fractionally_and_caps_without_reads_consuming_time(active_game):
    game = active_game
    tournament = game['tournament']
    now = timezone.now()
    with freeze_time(now):
        listing = next(row for row in snapshot(game['alice'], tournament)['listings'] if row['item'] == 'timber')
        action(game['alice'], tournament, 'fill_listing', listing_id=listing['id'], quantity=100)
    for seconds in (1, 30, 71):
        with freeze_time(now + timedelta(seconds=seconds)):
            assert snapshot(game['alice'], tournament)['market_allowances']['timber']['available'] == 0
    with freeze_time(now + timedelta(seconds=72)):
        state = action(game['alice'], tournament, 'fill_listing', listing_id=listing['id'], quantity=1)
        assert state['market_allowances']['timber']['available'] == 0
        assert state['market_allowances']['stone']['available'] == 100
    with freeze_time(now + timedelta(hours=10)):
        allowance = snapshot(game['alice'], tournament)['market_allowances']['timber']
        assert allowance['available'] == allowance['capacity'] == 100


def test_buy_order_fill_consumes_buyers_allowance_and_bulk_rejection_is_atomic(active_game):
    game = active_game
    tournament = game['tournament']
    now = timezone.now()
    with freeze_time(now):
        buyer_state = action(
            game['alice'], tournament, 'create_listing', kind='buy', item='timber', quantity=101, price=1
        )
        buy = buyer_state['listings'][-1]
        assert buyer_state['market_allowances']['timber']['available'] == 100
        tournament.refresh_from_db()
        tournament.state['players'][str(game['bob_wallet'].owner_id)]['inventory']['timber'] = 101
        tournament.save(update_fields=['state'])
        action(game['bob'], tournament, 'fill_listing', listing_id=buy['id'], quantity=100)
        action(game['bob'], tournament, 'fill_listing', listing_id=buy['id'], quantity=1, expected=400)
        buyer_state = snapshot(game['alice'], tournament)
        assert buyer_state['market_allowances']['timber']['available'] == 0
        assert snapshot(game['bob'], tournament)['market_allowances']['timber']['available'] == 100
        stone = next(row for row in buyer_state['listings'] if row['item'] == 'stone')
        timber = next(row for row in buyer_state['listings'] if row['item'] == 'timber' and row['kind'] == 'sell')
        action(
            game['alice'],
            tournament,
            'fill_listings',
            orders=[
                {'listing_id': stone['id'], 'quantity': 10},
                {'listing_id': timber['id'], 'quantity': 1},
            ],
            expected=400,
        )
        after = snapshot(game['alice'], tournament)
        assert after['viewer'] == buyer_state['viewer']
        assert after['market_allowances'] == buyer_state['market_allowances']
        assert after['listings'] == buyer_state['listings']


def test_simultaneous_teammates_cannot_exceed_shared_allowance(active_game):
    game = active_game
    teammate, _ = add_teammate(game)
    listing = next(row for row in snapshot(game['alice'], game['tournament'])['listings'] if row['item'] == 'timber')
    results = race(
        *[
            lambda user=user: post_as(user, game['tournament'], 'fill_listing', listing_id=listing['id'], quantity=60)
            for user in (game['alice_wallet'].owner, teammate)
        ]
    )
    assert sorted(status for status, _ in results) == [200, 400]
    assert snapshot(game['alice'], game['tournament'])['market_allowances']['timber']['available'] == 40
