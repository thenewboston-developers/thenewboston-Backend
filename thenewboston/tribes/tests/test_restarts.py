"""Restart the playtest without losing rosters, wallet history, or already funded coins."""

import copy
import json
from datetime import UTC, date, datetime
from io import StringIO
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.db.models import Sum
from freezegun import freeze_time
from model_bakery import baker
from rest_framework.exceptions import ValidationError

from thenewboston.currencies.models import Mint
from thenewboston.social.models import Post
from thenewboston.tribes import services
from thenewboston.tribes.management.commands.verify_tribes import verify_tournament
from thenewboston.tribes.models import ActionReceipt, Activity, MoneyEntry, Tournament, TournamentRestart
from thenewboston.tribes.restarts import RESTART_ACTIVITY_TEXT, restart_tournaments
from thenewboston.tribes.rules import distance
from thenewboston.wallets.models import Wallet

from .test_integrity import action, snapshot

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def restart_clock():
    with freeze_time('2026-11-29T22:00:00-05:00'):
        yield


@pytest.fixture
def restart_game(tribes_game):
    game = tribes_game
    tournament = game['tournament']
    currency = game['alice_wallet'].currency
    currency.domain = ''
    currency.save(update_fields=['domain'])
    teammate = baker.make('users.User')
    services.add_participant(tournament.pk, teammate.pk, actor=game['admin'])
    services.assign_participant(tournament.pk, teammate.pk, game['alice_tribe'], actor=game['admin'])
    game['teammate_wallet'] = baker.make('wallets.Wallet', owner=teammate, currency=currency, balance=1000)
    game['funding_wallet'] = baker.make('wallets.Wallet', owner=game['admin'], currency=currency, balance=25000)
    Wallet.objects.filter(pk=game['bob_wallet'].pk).update(balance=6000)
    game['bob_wallet'].refresh_from_db()
    tournament.starts_at = datetime(2026, 11, 29, 23, tzinfo=UTC)
    tournament.ends_at = datetime(2026, 12, 6, 23, tzinfo=UTC)
    tournament.save(update_fields=['starts_at', 'ends_at'])
    services.advance_tournament(tournament.pk)
    action(game['alice'], tournament, 'treasury_deposit', amount=600)
    action(game['alice'], tournament, 'create_listing', kind='buy', item='coal', quantity=10, price=12)
    state = action(
        game['alice'], tournament, 'create_listing', kind='buy', item='stone', quantity=10, price=8, account='tribe'
    )
    listing = next(row for row in state['listings'] if row['user_id'] is None and row['item'] == 'timber')
    action(game['alice'], tournament, 'fill_listing', listing_id=listing['id'], quantity=10, account='personal')
    action(game['alice'], tournament, 'message', to_tribe_id=game['alice_tribe'], text='Keep our team coordination.')
    tournament.refresh_from_db()
    tribe = next(row for row in tournament.state['tribes'] if row['id'] == game['alice_tribe'])
    tribe.update(emblem='🐺', emblem_image='images/our-team.png', motto='Same team', description='Our shared plans')
    tribe['inventory'].update(lumber=20, stone=20, bread=10)
    own = [plot for plot in tournament.state['plots'] if plot['tribe_id'] == tribe['id']]
    target = next(
        plot
        for plot in tournament.state['plots']
        if plot['tribe_id'] is None and any(distance(plot, home) <= 1 for home in own)
    )
    tournament.save(update_fields=['state'])
    action(game['alice'], tournament, 'queue', kind='gather', plot_id=own[0]['id'], hours=1)
    action(game['alice'], tournament, 'purchase_land', plot_id=target['id'])
    tournament.refresh_from_db()
    assert any(job['kind'] == 'settle' and job['status'] == 'queued' for job in tournament.state['jobs'])
    verify_tournament(tournament)
    game['operation_key'] = uuid4()
    return game


def restart(game, **changes):
    arguments = {
        'tournament_ids': [game['tournament'].pk],
        'start_date': date(2026, 11, 30),
        'timezone_name': 'America/New_York',
        'actor': game['admin'],
        'target_balance': 5000,
        'operation_key': game['operation_key'],
        'apply': True,
    }
    return restart_tournaments(**(arguments | changes))


def database_snapshot():
    return {
        'tournaments': list(Tournament.objects.order_by('pk').values()),
        'wallets': list(Wallet.objects.order_by('pk').values()),
        'money': list(MoneyEntry.objects.order_by('pk').values()),
        'receipts': list(ActionReceipt.objects.order_by('pk').values()),
        'activity': list(Activity.objects.order_by('pk').values()),
        'posts': list(Post.objects.order_by('pk').values()),
        'restarts': list(TournamentRestart.objects.order_by('pk').values()),
        'mints': list(Mint.objects.order_by('pk').values()),
    }


def test_restart_preview_does_not_mutate_or_create_missing_wallets(restart_game):
    game = restart_game
    game['teammate_wallet'].delete()
    before = database_snapshot()
    result = restart(game, apply=False)
    assert result['applied'] is False
    assert result['total_topup'] > 0
    assert database_snapshot() == before


def test_restart_refunds_all_reserves_tops_up_deficits_and_preserves_history(restart_game):
    game = restart_game
    tournament = game['tournament']
    before = copy.deepcopy(tournament.state)
    old_activity_ids = list(tournament.activity.values_list('pk', flat=True))
    assert old_activity_ids
    old_money = list(tournament.money_entries.order_by('pk').values())
    old_receipts = list(ActionReceipt.objects.filter(tournament=tournament).order_by('pk').values())
    mint_count = Mint.objects.count()
    wallet_total = Wallet.objects.aggregate(total=Sum('balance'))['total']
    result = restart(game)
    tournament.refresh_from_db()
    rows = {row['user_id']: row for row in result['players']}
    alice_id = game['alice_wallet'].owner_id
    teammate_id = game['teammate_wallet'].owner_id
    assert rows[alice_id]['refund'] == 420  # Personal buy escrow plus half the complete tribe reserve.
    assert rows[teammate_id]['refund'] == 300
    assert rows[alice_id]['topup'] == 4320
    assert rows[teammate_id]['topup'] == 3700
    assert rows[game['bob_wallet'].owner_id]['topup'] == 0
    assert result['total_topup'] == 8020
    for key, expected in [('alice_wallet', 5000), ('teammate_wallet', 5000), ('bob_wallet', 6000)]:
        game[key].refresh_from_db()
        assert game[key].balance == expected
    game['funding_wallet'].refresh_from_db()
    assert game['funding_wallet'].balance == 16980
    # Only reserve refunds increase the sum of wallets; grants transfer existing coins, never mint.
    assert Wallet.objects.aggregate(total=Sum('balance'))['total'] == wallet_total + 720
    assert Mint.objects.count() == mint_count
    transfers = Post.objects.filter(owner=game['admin']).order_by('recipient_id')
    assert transfers.count() == 2
    assert sum(transfers.values_list('price_amount', flat=True)) == 8020
    assert set(transfers.values_list('recipient_id', flat=True)) == {alice_id, teammate_id}
    assert set(row['transfer_post_id'] for row in rows.values() if row['topup']) == set(
        transfers.values_list('pk', flat=True)
    )
    assert tournament.status == 'upcoming'
    assert tournament.starts_at == datetime(2026, 11, 30, 23, tzinfo=UTC)
    assert tournament.ends_at == datetime(2026, 12, 6, 23, tzinfo=UTC)
    assert tournament.total_deposited == 740
    assert tournament.total_withdrawn == 720
    assert tournament.system_revenue == 20
    assert (
        list(tournament.money_entries.filter(pk__in=[row['id'] for row in old_money]).order_by('pk').values())
        == old_money
    )
    assert list(ActionReceipt.objects.filter(tournament=tournament).order_by('pk').values()) == old_receipts
    assert tournament.state['next_id'] == before['next_id']
    assert tournament.state['messages'] == before['messages']
    markers = list(tournament.activity.order_by('pk'))
    assert not Activity.objects.filter(pk__in=old_activity_ids).exists()
    assert len(markers) == len(before['tribes'])
    assert {marker.tribe_id for marker in markers} == {tribe['id'] for tribe in before['tribes']}
    assert all(marker.text == RESTART_ACTIVITY_TEXT for marker in markers)
    assert tournament.state['activity_start_id'] == markers[0].pk
    assert tournament.state['battle'] is None
    for field in ('plots', 'jobs', 'units', 'listings'):
        assert tournament.state[field] == []
    for tribe, previous in zip(tournament.state['tribes'], before['tribes'], strict=True):
        for field in ('id', 'name', 'members', 'founder_id', 'emblem', 'emblem_image', 'motto', 'description'):
            assert tribe[field] == previous[field]
        assert tribe['treasury'] == 0
        assert tribe['inventory'] == {}
        assert 'market_allowances' not in tribe
    for player in tournament.state['players'].values():
        assert player['inventory'] == player['production'] == player['experience'] == {}
    archive = TournamentRestart.objects.get(operation_key=game['operation_key'])
    assert archive.snapshot[str(tournament.pk)]['state'] == before
    assert archive.result['total_topup'] == 8020
    assert verify_tournament(tournament) == 20


def test_restart_retries_are_idempotent_and_changed_specifications_are_rejected(restart_game):
    game = restart_game
    first = restart(game)
    after = database_snapshot()
    repeated = restart(game)
    assert repeated['already_applied'] is True
    assert repeated['total_topup'] == first['total_topup']
    assert database_snapshot() == after
    with pytest.raises(ValidationError, match='different settings'):
        restart(game, target_balance=6000)
    assert database_snapshot() == after


def test_restart_preserves_diplomacy_read_positions_and_new_letters_remain_unread(restart_game):
    game = restart_game
    tournament = game['tournament']
    state = action(game['bob'], tournament, 'message', to_tribe_id=game['alice_tribe'], text='Before the restart')
    previous_id = state['messages'][-1]['id']
    services.mark_messages_read(game['alice_wallet'].owner, tournament.pk, game['bob_tribe'], previous_id)
    restart(game)
    assert snapshot(game['alice'], tournament)['diplomacy_unread'][0]['unread_count'] == 0
    with freeze_time(datetime(2026, 11, 30, 3, 0, 3, tzinfo=UTC)):
        state = action(game['bob'], tournament, 'message', to_tribe_id=game['alice_tribe'], text='After the restart')
        latest_id = state['messages'][-1]['id']
        assert latest_id > previous_id
        assert snapshot(game['alice'], tournament)['diplomacy_unread'] == [
            {'tribe_id': game['bob_tribe'], 'unread_count': 1, 'latest_message_id': latest_id}
        ]


def test_insufficient_funding_rolls_back_the_entire_restart(restart_game):
    game = restart_game
    Wallet.objects.filter(pk=game['funding_wallet'].pk).update(balance=10)
    before = database_snapshot()
    with pytest.raises(ValidationError, match='cannot cover'):
        restart(game)
    assert database_snapshot() == before


def test_transfer_failure_rolls_back_refunds_reset_and_prior_topups(restart_game, monkeypatch):
    from thenewboston.tribes import restarts

    game = restart_game
    before = database_snapshot()
    transfer = restarts.transfer_coins
    count = 0

    def fail_second_transfer(**kwargs):
        nonlocal count
        count += 1
        if count == 2:
            raise RuntimeError('Simulated transfer failure')
        return transfer(**kwargs)

    monkeypatch.setattr(restarts, 'transfer_coins', fail_second_transfer)
    with pytest.raises(RuntimeError, match='Simulated transfer failure'):
        restart(game)
    assert count == 2
    assert database_snapshot() == before


def test_restart_command_defaults_to_preview_and_keeps_original_end(restart_game):
    game = restart_game
    before = database_snapshot()
    output = StringIO()
    call_command(
        'restart_tribes_tournaments',
        '--tournament',
        str(game['tournament'].pk),
        '--start-date',
        '2026-11-30',
        '--funding-user',
        game['admin'].username,
        '--operation-key',
        str(game['operation_key']),
        stdout=output,
    )
    result = json.loads(output.getvalue())
    assert result['applied'] is False
    assert result['tournaments'][0]['starts_at'] == '2026-11-30T18:00:00-05:00'
    assert result['tournaments'][0]['ends_at'] == '2026-12-06T23:00:00+00:00'
    assert database_snapshot() == before


def test_two_tournaments_keep_their_times_and_shared_players_receive_one_topup(restart_game):
    game = restart_game
    second = services.create_tournament(
        title='Midnight playtest',
        starts_at=datetime(2026, 11, 30, 23, tzinfo=UTC),
        max_players=6,
        actor=game['admin'],
    )
    for user in (game['alice_wallet'].owner, game['admin']):
        services.add_participant(second.pk, user.pk, actor=game['admin'])
        services.create_tribe(second.pk, name=f'Team {user.pk}', founder_id=user.pk, actor=game['admin'])
    second.starts_at = datetime(2026, 11, 29, 5, tzinfo=UTC)
    second.ends_at = datetime(2026, 12, 6, 5, tzinfo=UTC)
    second.save(update_fields=['starts_at', 'ends_at'])
    services.advance_tournament(second.pk)
    action(game['alice'], second, 'treasury_deposit', amount=100)
    ids = [second.pk, game['tournament'].pk]
    preview = restart(game, tournament_ids=ids, apply=False)
    result = restart(game, tournament_ids=ids)
    second.refresh_from_db()
    assert second.starts_at == datetime(2026, 11, 30, 5, tzinfo=UTC)
    assert second.ends_at == datetime(2026, 12, 6, 5, tzinfo=UTC)
    assert second.total_deposited == second.total_withdrawn == 100
    assert verify_tournament(second) == 0
    rows = {row['user_id']: row for row in result['players']}
    assert len(result['players']) == len(rows) == 4
    assert rows[game['alice_wallet'].owner_id]['refund'] == 520
    assert result['total_topup'] == 8020
    assert Post.objects.filter(owner=game['admin'], recipient=game['alice_wallet'].owner).count() == 1
    game['funding_wallet'].refresh_from_db()
    assert rows[game['admin'].pk]['balance_after'] == game['funding_wallet'].balance == 16980
    preview_funder = next(row for row in preview['players'] if row['user_id'] == game['admin'].pk)
    assert preview_funder['balance_after'] == 16980
