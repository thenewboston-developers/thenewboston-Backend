from copy import deepcopy
from datetime import timedelta
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone
from freezegun import freeze_time
from rest_framework.exceptions import ValidationError

from thenewboston.game_rewards.models import GameFund, GameFundDeposit
from thenewboston.game_rewards.services import contribute
from thenewboston.general.enums import NotificationType
from thenewboston.notifications.models import Notification
from thenewboston.product_analytics.models import AnalyticsEvent, GameAnalyticsContext
from thenewboston.social.models import Post
from thenewboston.tribes.accounting import (
    TribesMaintenance,
    assert_writes_enabled,
    pause_tribes,
    processing_enabled,
    transfer_historical_revenue,
    transfer_tournament_revenue,
    transition_gameplay,
    verify_accounting,
    verify_fund,
)
from thenewboston.tribes.models import (
    ActionReceipt,
    Activity,
    DiplomacyReadReceipt,
    MoneyEntry,
    Tournament,
    TournamentParticipant,
    TournamentRestart,
    TournamentRevenueTransfer,
    TribesControl,
    TribesTransition,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def accounting_clock():
    with freeze_time('2026-12-08T12:00:00Z'):
        yield


@pytest.fixture
def settled_tournament(bucky_tnb_wallet):
    now = timezone.now()
    pause_tribes()
    tournament = Tournament.objects.create(
        title='Synthetic settled tournament',
        max_players=20,
        status='finished',
        starts_at=now - timedelta(days=8),
        ends_at=now - timedelta(days=2),
        currency=bucky_tnb_wallet.currency,
        total_deposited=500,
        total_withdrawn=350,
        system_revenue=150,
        state={
            'tribes': [{'id': 1, 'treasury': 0, 'members': [{'id': bucky_tnb_wallet.owner_id}]}],
            'listings': [{'id': 2, 'kind': 'buy', 'quantity': 0, 'price': 3}],
            'jobs': [{'id': 3, 'kind': 'settle', 'status': 'cancelled', 'reserved_tnb': 20}],
            'messages': [{'id': 4, 'text': 'Disposable gameplay'}],
        },
    )
    with transaction.atomic():
        bucky_tnb_wallet.change_balance(-150, should_stream=False)
    MoneyEntry.objects.create(tournament=tournament, wallet=bucky_tnb_wallet, amount=500, reason='deposit')
    MoneyEntry.objects.create(tournament=tournament, wallet=bucky_tnb_wallet, amount=-350, reason='tournament_refund')
    return tournament


def test_revenue_transfer_is_source_labelled_exactly_once_and_conserved(settled_tournament, bucky_tnb_wallet):
    tournament = settled_tournament
    plan = transfer_historical_revenue([tournament.pk])
    assert plan['tournaments'][0]['amount'] == 150
    assert not TournamentRevenueTransfer.objects.exists()
    assert not GameFund.objects.exists()
    first = transfer_historical_revenue([tournament.pk], apply=True)
    retry = transfer_historical_revenue([tournament.pk], apply=True)
    assert first['tournaments'][0]['receipt_id'] == retry['tournaments'][0]['receipt_id']
    assert retry['tournaments'][0]['already_transferred']
    receipt = TournamentRevenueTransfer.objects.get()
    assert receipt.amount == receipt.source_system_revenue == 150
    assert len(receipt.source_money_entries) == 2
    assert receipt.source_money_entries[1]['amount'] == -350
    assert GameFundDeposit.objects.count() == 0
    assert GameFund.objects.get().balance == 150
    assert tournament.system_revenue == 150
    assert verify_accounting(tournament) == 0
    assert verify_fund() == {'balance': 150, 'tournament_revenue': 150}
    bucky_tnb_wallet.refresh_from_db()
    assert bucky_tnb_wallet.balance + GameFund.objects.get().balance == 1000


def test_source_totals_and_receipts_cannot_change_after_transfer(settled_tournament):
    transfer_historical_revenue([settled_tournament.pk], apply=True)
    MoneyEntry.objects.filter(tournament=settled_tournament, amount=500).update(reason='altered')
    with pytest.raises(ValidationError, match='archived source'):
        verify_accounting(settled_tournament)


def test_transfer_failure_rolls_back_fund_and_receipt(settled_tournament):
    with pytest.raises(RuntimeError), transaction.atomic():
        locked = Tournament.objects.select_for_update().get(pk=settled_tournament.pk)
        transfer_tournament_revenue(locked)
        raise RuntimeError('settlement save failed')
    assert not TournamentRevenueTransfer.objects.exists()
    assert not GameFund.objects.exists()


@pytest.mark.parametrize('corruption', ['active', 'treasury', 'ledger', 'escrow', 'future_deadline'])
def test_unsettled_or_inconsistent_history_cannot_transfer(settled_tournament, corruption):
    tournament = settled_tournament
    if corruption == 'active':
        tournament.status = 'active'
    elif corruption == 'treasury':
        tournament.state['tribes'][0]['treasury'] = 1
    elif corruption == 'escrow':
        tournament.state['listings'][0]['quantity'] = 1
    elif corruption == 'future_deadline':
        tournament.ends_at = timezone.now() + timedelta(days=1)
    else:
        tournament.money_entries.filter(amount=500).delete()
    tournament.save()
    with pytest.raises(ValidationError):
        transfer_historical_revenue([tournament.pk], apply=True)
    assert not TournamentRevenueTransfer.objects.exists()
    assert not GameFund.objects.exists()


def test_fund_receipts_include_donations_and_tournament_sources(settled_tournament, dmitry_tnb_wallet):
    contribute(user=dmitry_tnb_wallet.owner, amount=25, request_id=uuid4())
    transfer_historical_revenue([settled_tournament.pk], apply=True)
    assert verify_fund() == {'balance': 175, 'tournament_revenue': 150}
    assert GameFundDeposit.objects.count() == TournamentRevenueTransfer.objects.count() == 1


@freeze_time('2026-12-08T12:00:00Z')
def test_explicit_reset_preserves_every_financial_row_and_unrelated_data(
    settled_tournament, bucky_tnb_wallet, dmitry_tnb_wallet
):
    tournament = settled_tournament
    user = bucky_tnb_wallet.owner
    ActionReceipt.objects.create(
        tournament=tournament, actor=user, request_id=uuid4(), fingerprint='abc', action='deposit'
    )
    restart = TournamentRestart.objects.create(
        operation_key=uuid4(), actor=user, specification={}, snapshot={'financial': 1}, result={'topup': 42}
    )
    Activity.objects.create(tournament=tournament, tribe_id=1, user=user, text='Disposable history')
    TournamentParticipant.objects.create(tournament=tournament, user=user)
    DiplomacyReadReceipt.objects.create(tournament=tournament, user=user, tribe_id=1, from_tribe_id=2, message_id=4)
    sentinel = Post.objects.create(owner=dmitry_tnb_wallet.owner, content='Unrelated application data')
    old_mention = Notification.objects.create(
        owner=user, payload={'notification_type': NotificationType.TRIBES_MENTION.value, 'tournament_id': tournament.pk}
    )
    other_mention = Notification.objects.create(
        owner=user,
        payload={'notification_type': NotificationType.TRIBES_MENTION.value, 'tournament_id': tournament.pk + 1000},
    )
    unrelated_notification = Notification.objects.create(
        owner=user, payload={'notification_type': 'FOLLOW', 'tournament_id': tournament.pk}
    )
    old_context = GameAnalyticsContext.objects.create(key=f'tribes_queue:{tournament.pk}:1', user_id=user.pk)
    unrelated_context = GameAnalyticsContext.objects.create(key='casino_round:1', user_id=user.pk)
    historical_event = AnalyticsEvent.objects.create(
        key=f'tribes_action:{tournament.pk}', event='tribes_action_succeeded', distinct_id=str(user.pk)
    )
    before = deepcopy(tournament.state)
    wallets_before = [(wallet.pk, wallet.balance) for wallet in (bucky_tnb_wallet, dmitry_tnb_wallet)]
    pause_tribes()
    transfer_historical_revenue([tournament.pk], apply=True)
    key = uuid4()
    plan = transition_gameplay(operation_key=key, tournament_ids=[tournament.pk])
    assert not plan['applied']
    tournament.refresh_from_db()
    assert tournament.state == before
    result = transition_gameplay(operation_key=key, tournament_ids=[tournament.pk], apply=True)
    retry = transition_gameplay(operation_key=key, tournament_ids=[tournament.pk], apply=True)
    assert result['retired_tournament_ids'] == [tournament.pk]
    assert retry['already_applied']
    tournament.refresh_from_db()
    assert tournament.state == {} and tournament.gameplay_retired_at
    assert not Activity.objects.filter(tournament=tournament).exists()
    assert not TournamentParticipant.objects.filter(tournament=tournament).exists()
    assert not DiplomacyReadReceipt.objects.filter(tournament=tournament).exists()
    assert MoneyEntry.objects.filter(tournament=tournament).count() == 2
    assert ActionReceipt.objects.filter(tournament=tournament).count() == 1
    assert TournamentRestart.objects.get(pk=restart.pk).result == {'topup': 42}
    assert Post.objects.get(pk=sentinel.pk).content == 'Unrelated application data'
    assert not Notification.objects.filter(pk=old_mention.pk).exists()
    assert Notification.objects.filter(pk__in=[other_mention.pk, unrelated_notification.pk]).count() == 2
    assert not GameAnalyticsContext.objects.filter(pk=old_context.pk).exists()
    assert GameAnalyticsContext.objects.filter(pk=unrelated_context.pk).exists()
    assert AnalyticsEvent.objects.filter(pk=historical_event.pk).exists()
    assert result['deleted_tribes_mentions'] == 1
    for wallet, (_, amount) in zip((bucky_tnb_wallet, dmitry_tnb_wallet), wallets_before, strict=True):
        wallet.refresh_from_db()
        assert wallet.balance == amount
    assert TribesTransition.objects.count() == 1
    assert TribesTransition.objects.get().snapshot[str(tournament.pk)]['source_sha256']
    assert verify_accounting(tournament) == 0
    assert not processing_enabled()
    with pytest.raises(TribesMaintenance):
        assert_writes_enabled()


@freeze_time('2026-12-06T23:30:00Z')
def test_settled_tournaments_can_transfer_and_retire_after_their_actual_deadline(settled_tournament):
    tournament = settled_tournament
    tournament.ends_at = timezone.now() - timedelta(minutes=30)
    tournament.save(update_fields=['ends_at'])
    transfer_historical_revenue([tournament.pk], apply=True)
    key = uuid4()
    result = transition_gameplay(operation_key=key, tournament_ids=[tournament.pk], apply=True)
    retry = transition_gameplay(operation_key=key, tournament_ids=[tournament.pk], apply=True)
    tournament.refresh_from_db()
    assert result['retired_tournament_ids'] == [tournament.pk]
    assert retry['already_applied']
    assert tournament.gameplay_retired_at and tournament.state == {}
    assert verify_accounting(tournament) == 0
    assert verify_fund() == {'balance': 150, 'tournament_revenue': 150}
    assert TournamentRevenueTransfer.objects.count() == TribesTransition.objects.count() == 1
    assert not processing_enabled()


@freeze_time('2026-12-08T12:00:00Z')
def test_reset_requires_all_tournaments_and_revenue_receipts(settled_tournament):
    pause_tribes()
    with pytest.raises(ValidationError, match='every non-retired'):
        transition_gameplay(operation_key=uuid4(), tournament_ids=[], apply=True)
    with pytest.raises(ValidationError, match='revenue transfer'):
        transition_gameplay(operation_key=uuid4(), tournament_ids=[settled_tournament.pk], apply=True)


def test_pause_does_not_touch_shared_processing_or_wallets(settings, settled_tournament):
    schedule = deepcopy(settings.CELERY_BEAT_SCHEDULE)
    TribesControl.objects.update_or_create(
        pk=1, defaults={'writes_enabled': True, 'processing_enabled': True, 'transition_completed': True}
    )
    pause_tribes()
    assert settings.CELERY_BEAT_SCHEDULE == schedule
    assert not processing_enabled()
    with pytest.raises(TribesMaintenance):
        assert_writes_enabled()


def test_command_is_dry_run_by_default(settled_tournament, capsys):
    call_command('tribes_cutover', 'transfer', tournament=[settled_tournament.pk])
    assert '"applied": false' in capsys.readouterr().out
    assert not TournamentRevenueTransfer.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_transfer_requests_credit_the_fund_once(settled_tournament):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import close_old_connections

    def transfer():
        close_old_connections()
        try:
            return transfer_historical_revenue([settled_tournament.pk], apply=True)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: transfer(), range(2)))
    assert results[0]['tournaments'][0]['receipt_id'] == results[1]['tournaments'][0]['receipt_id']
    assert TournamentRevenueTransfer.objects.count() == 1
    assert GameFund.objects.get().balance == 150


@pytest.mark.django_db(transaction=True)
def test_pause_waits_for_in_flight_new_game_transactions():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import close_old_connections

    held, release, pause_started = Event(), Event(), Event()
    TribesControl.objects.update_or_create(
        pk=1, defaults={'writes_enabled': True, 'processing_enabled': True, 'transition_completed': True}
    )

    def ongoing_action():
        close_old_connections()
        try:
            with transaction.atomic():
                assert_writes_enabled()
                held.set()
                assert release.wait(5)
        finally:
            close_old_connections()

    def pause():
        close_old_connections()
        try:
            pause_started.set()
            return pause_tribes()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        action = executor.submit(ongoing_action)
        assert held.wait(5)
        paused = executor.submit(pause)
        assert pause_started.wait(5)
        assert not paused.done()
        release.set()
        action.result(timeout=5)
        assert paused.result(timeout=5)['writes_enabled'] is False
    with transaction.atomic(), pytest.raises(TribesMaintenance):
        assert_writes_enabled()


@freeze_time('2026-12-06T23:30:00Z')
@pytest.mark.parametrize('apply', [False, True])
@pytest.mark.parametrize('operation', ['transfer', 'reset'])
@pytest.mark.parametrize('unfinished', ['active', 'future_deadline'])
def test_cutover_still_requires_finished_tournaments_past_their_deadline(
    settled_tournament, unfinished, operation, apply
):
    tournament = settled_tournament
    tournament.ends_at = timezone.now() - timedelta(minutes=30)
    if unfinished == 'active':
        tournament.status = 'active'
    else:
        tournament.ends_at = timezone.now() + timedelta(minutes=30)
    tournament.save(update_fields=['ends_at', 'status'])
    with pytest.raises(ValidationError, match='settlement'):
        if operation == 'transfer':
            transfer_historical_revenue([tournament.pk], apply=apply)
        else:
            transition_gameplay(operation_key=uuid4(), tournament_ids=[tournament.pk], apply=apply)
    assert not TournamentRevenueTransfer.objects.exists()
    assert not TribesTransition.objects.exists()
    assert not GameFund.objects.exists()
    tournament.refresh_from_db()
    assert not tournament.gameplay_retired_at and tournament.state


def test_historical_transfer_requires_paused_writes_and_processing(settled_tournament):
    TribesControl.objects.filter(pk=1).update(writes_enabled=True, processing_enabled=True, transition_completed=True)
    assert transfer_historical_revenue([settled_tournament.pk])['tournaments'][0]['amount'] == 150
    with pytest.raises(ValidationError, match='Pause Tribes'):
        transfer_historical_revenue([settled_tournament.pk], apply=True)
    assert not TournamentRevenueTransfer.objects.exists()
    assert not GameFund.objects.exists()
