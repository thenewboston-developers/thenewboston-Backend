"""Financial evidence and explicit, fail-closed Tribes maintenance.

Lock order: tournament(s), game fund, then wallets. A fund transfer never edits
wallets or pretends to be a donation. Historical source totals stay cumulative.
"""

import hashlib
import json
from uuid import UUID

from django.apps import apps
from django.db import connection, transaction
from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError

from thenewboston.game_rewards.models import GameFund, GameFundDeposit, GameRewardDecision
from thenewboston.game_rewards.services import MAX_TOTAL, _locked_fund
from thenewboston.general.enums import NotificationType
from thenewboston.notifications.models import Notification
from thenewboston.product_analytics.models import GameAnalyticsContext

from .accounting_models import TournamentRevenueTransfer, TribesControl, TribesTransition
from .models import Activity, DiplomacyReadReceipt, Tournament, TournamentParticipant, TournamentRestart

# A dedicated two-int PostgreSQL advisory namespace, unrelated to shared queues.
GATE_LOCK = (1414678850, 504)


class TribesMaintenance(APIException):
    status_code = 503
    default_detail = 'Tribes is paused for maintenance. Other games and wallets remain available.'
    default_code = 'tribes_maintenance'


def _shared_gate():
    if connection.vendor != 'postgresql' or not connection.in_atomic_block:
        return True  # Outside a transaction this is a preliminary check only.
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_xact_lock_shared(%s, %s)', GATE_LOCK)
        return cursor.fetchone()[0]


def _exclusive_gate():
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s, %s)', GATE_LOCK)


def assert_writes_enabled():
    if (
        not _shared_gate()
        or not TribesControl.objects.filter(pk=1, writes_enabled=True, transition_completed=True).exists()
    ):
        raise TribesMaintenance()


def processing_enabled():
    return (
        _shared_gate()
        and TribesControl.objects.filter(pk=1, processing_enabled=True, transition_completed=True).exists()
    )


def lock_revenue_fund():
    """Call before settlement acquires any wallet lock; caller holds tournament lock."""
    return _locked_fund()


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def money_evidence(tournament):
    return [
        {
            'id': entry.pk,
            'wallet_id': entry.wallet_id,
            'user_id': entry.wallet.owner_id,
            'currency_id': entry.wallet.currency_id,
            'amount': entry.amount,
            'reason': entry.reason,
            'created_at': entry.created_at.isoformat(),
        }
        for entry in tournament.money_entries.select_related('wallet').order_by('pk')
    ]


def held_balances(tournament):
    state = tournament.state
    treasury = sum(country['treasury'] for country in state.get('tribes', []))
    buy_escrow = sum(
        listing['quantity'] * listing['price'] for listing in state.get('listings', []) if listing['kind'] == 'buy'
    )
    land_escrow = sum(
        job.get('reserved_tnb', 0) for job in state.get('jobs', []) if job['status'] in ('queued', 'working')
    )
    from .contracts import held

    return {
        'treasury': treasury,
        'buy_escrow': buy_escrow,
        'land_escrow': land_escrow,
        'contract_escrow': held(state),
    }


def verify_accounting(tournament):
    """Check gross source receipts AND the amount that has left for the rewards fund."""
    ledger = tournament.money_entries.aggregate(
        deposited=Sum('amount', filter=Q(amount__gt=0)), withdrawn=Sum('amount', filter=Q(amount__lt=0))
    )
    if (tournament.total_deposited, tournament.total_withdrawn) != (
        ledger['deposited'] or 0,
        -(ledger['withdrawn'] or 0),
    ):
        raise ValidationError(f'Tournament {tournament.pk}: wallet ledger does not match source totals.')
    if tournament.money_entries.exclude(wallet__currency_id=tournament.currency_id).exists():
        raise ValidationError(f'Tournament {tournament.pk}: wallet currency differs from tournament currency.')
    if any(country['treasury'] < 0 for country in tournament.state.get('tribes', [])):
        raise ValidationError(f'Tournament {tournament.pk}: a country treasury is negative.')
    if any(listing['quantity'] < 0 or listing['price'] <= 0 for listing in tournament.state.get('listings', [])):
        raise ValidationError(f'Tournament {tournament.pk}: invalid market quantity or price.')
    if any(job.get('reserved_tnb', 0) < 0 for job in tournament.state.get('jobs', [])):
        raise ValidationError(f'Tournament {tournament.pk}: negative work escrow.')
    if any(
        not 0 <= line['paid'] <= line['reward'] or not 0 <= line['delivered'] <= line['quantity']
        for contract in tournament.state.get('contracts', [])
        for line in contract['lines']
    ):
        raise ValidationError(f'Tournament {tournament.pk}: a job paid or received more than it asked for.')
    if tournament.status == 'finished' and any(
        job['status'] in ('queued', 'working') for job in tournament.state.get('jobs', [])
    ):
        raise ValidationError(f'Tournament {tournament.pk}: unfinished work remains after settlement.')
    balances = held_balances(tournament)
    if min(balances.values()) < 0:
        raise ValidationError(f'Tournament {tournament.pk}: a held balance is negative.')
    if tournament.status == 'finished' and any(balances.values()):
        raise ValidationError(f'Tournament {tournament.pk}: unsettled TNB remains.')
    transfer = TournamentRevenueTransfer.objects.filter(tournament=tournament).first()
    transferred = transfer.amount if transfer else 0
    if transfer:
        if tournament.status != 'finished' or (
            transfer.source_total_deposited,
            transfer.source_total_withdrawn,
            transfer.source_system_revenue,
            transfer.amount,
        ) != (
            tournament.total_deposited,
            tournament.total_withdrawn,
            tournament.system_revenue,
            tournament.system_revenue,
        ):
            raise ValidationError(f'Tournament {tournament.pk}: transferred source totals changed.')
        if transfer.source_sha256 != _digest(transfer.source_money_entries):
            raise ValidationError(f'Tournament {tournament.pk}: archived wallet receipts changed.')
        if transfer.source_money_entries != money_evidence(tournament):
            raise ValidationError(f'Tournament {tournament.pk}: wallet receipts differ from the archived source.')
    held = sum(balances.values())
    reserve = tournament.total_deposited - tournament.total_withdrawn - transferred
    untransferred = tournament.system_revenue - transferred
    if untransferred < 0 or reserve != held + untransferred:
        raise ValidationError(f'Tournament {tournament.pk}: TNB reserve is not conserved.')
    if tournament.gameplay_retired_at and (not transfer or tournament.state):
        raise ValidationError(f'Tournament {tournament.pk}: retirement is missing its financial receipt or reset.')
    return reserve


@transaction.atomic
def verify_fund():
    fund = GameFund.objects.select_for_update().filter(pk=1).first()
    if fund is None:
        return {'balance': 0, 'tournament_revenue': 0}
    donations = GameFundDeposit.objects.filter(fund=fund).aggregate(total=Sum('amount'))['total'] or 0
    transfers = TournamentRevenueTransfer.objects.filter(fund=fund).aggregate(total=Sum('amount'))['total'] or 0
    paid = GameRewardDecision.objects.filter(fund=fund, status='paid').aggregate(total=Sum('amount'))['total'] or 0
    if fund.total_deposited != donations + transfers or fund.total_paid != paid:
        raise ValidationError('Game fund source receipts do not match its totals.')
    if fund.balance + fund.total_paid != fund.total_deposited:
        raise ValidationError('Game fund balance is not conserved.')
    if (
        TournamentRevenueTransfer.objects.filter(fund=fund)
        .exclude(tournament__currency_id=fund.currency_id)
        .exclude(amount=0)
        .exists()
    ):
        raise ValidationError('Game fund tournament receipts have a different currency.')
    return {'balance': fund.balance, 'tournament_revenue': transfers}


def transfer_tournament_revenue(tournament):
    """Exactly once, inside a transaction holding this tournament's row lock.

    The caller must lock the fund BEFORE refund/payout wallet locks. The helper
    accepts the current locked object so settlement can save everything atomically.
    """
    if not connection.in_atomic_block:
        raise RuntimeError('Revenue transfer requires an atomic, locked tournament transaction.')
    verify_accounting(tournament)
    if tournament.status != 'finished' or tournament.ends_at > timezone.now():
        raise ValidationError('Only fully settled tournaments past their deadline can fund game rewards.')
    existing = TournamentRevenueTransfer.objects.filter(tournament=tournament).first()
    if existing:
        return existing
    fund = lock_revenue_fund()
    amount = tournament.system_revenue
    if amount and (not tournament.currency_id or tournament.currency.ticker != 'TNB'):
        raise ValidationError('Tournament revenue must have a configured TNB currency.')
    if amount and fund.currency_id not in (None, tournament.currency_id):
        raise ValidationError('Tournament and game fund currencies differ.')
    if fund.total_deposited + amount > MAX_TOTAL:
        raise ValidationError('The rewards fund has reached its safe balance limit.')
    evidence = money_evidence(tournament)
    receipt = TournamentRevenueTransfer.objects.create(
        tournament=tournament,
        fund=fund,
        amount=amount,
        source_total_deposited=tournament.total_deposited,
        source_total_withdrawn=tournament.total_withdrawn,
        source_system_revenue=tournament.system_revenue,
        source_money_entries=evidence,
        source_sha256=_digest(evidence),
    )
    if amount:
        fund.currency_id = tournament.currency_id
        fund.balance += amount
        fund.total_deposited += amount
        fund.save()
    verify_accounting(tournament)
    return receipt


@transaction.atomic
def transfer_historical_revenue(tournament_ids, *, apply=False):
    if apply:
        _exclusive_gate()
        _cutover_gate()
    ids = sorted(set(tournament_ids))
    tournaments = list(Tournament.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
    if len(tournaments) != len(ids):
        raise ValidationError('A requested tournament does not exist.')
    fund = GameFund.objects.select_for_update().filter(pk=1).first()
    pending = [t for t in tournaments if not TournamentRevenueTransfer.objects.filter(tournament=t).exists()]
    currency_ids = {t.currency_id for t in pending if t.system_revenue}
    if len(currency_ids) > 1 or (currency_ids and fund and fund.currency_id not in (None, *currency_ids)):
        raise ValidationError('Tournament and game fund currencies differ.')
    if any(t.system_revenue and (not t.currency_id or t.currency.ticker != 'TNB') for t in pending):
        raise ValidationError('Tournament revenue must have a configured TNB currency.')
    if (fund.total_deposited if fund else 0) + sum(t.system_revenue for t in pending) > MAX_TOTAL:
        raise ValidationError('The rewards fund has reached its safe balance limit.')
    result = []
    for tournament in tournaments:
        verify_accounting(tournament)
        if tournament.status != 'finished' or tournament.ends_at > timezone.now():
            raise ValidationError(f'Tournament {tournament.pk} has not finished settlement after its deadline.')
        previous = TournamentRevenueTransfer.objects.filter(tournament=tournament).first()
        receipt = transfer_tournament_revenue(tournament) if apply else previous
        result.append(
            {
                'tournament_id': tournament.pk,
                'amount': tournament.system_revenue,
                'already_transferred': previous is not None,
                'receipt_id': receipt.pk if receipt else None,
                'source_wallet_entries': tournament.money_entries.count(),
            }
        )
    return {'applied': apply, 'tournaments': result}


def pause_tribes():
    """Drain replacement-code transactions, then atomically close the Tribes gate."""
    with transaction.atomic():
        _exclusive_gate()
        control, _ = TribesControl.objects.select_for_update().get_or_create(pk=1)
        control.writes_enabled = control.processing_enabled = False
        control.save()
    return {'writes_enabled': False, 'processing_enabled': False}


def _cutover_gate():
    control = TribesControl.objects.select_for_update().get(pk=1)
    if control.writes_enabled or control.processing_enabled:
        raise ValidationError('Pause Tribes writes and processing before transitioning.')
    return control


@transaction.atomic
def transition_gameplay(*, operation_key, tournament_ids, apply=False):
    """Forward-only gameplay reset. Every financial row and migration record survives."""
    _exclusive_gate()
    operation_key = UUID(str(operation_key))
    specification = {'tournament_ids': sorted(set(tournament_ids))}
    existing = TribesTransition.objects.filter(operation_key=operation_key).first()
    if existing:
        if existing.specification != specification:
            raise ValidationError('This transition key already identifies a different set of tournaments.')
        return {**existing.result, 'already_applied': True}
    control = _cutover_gate()
    # Block concurrent administrator INSERTs as well as existing tournament actions.
    # This lock is used ONLY during explicit cutover, never during normal gameplay.
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('LOCK TABLE tribes_tournament IN SHARE ROW EXCLUSIVE MODE')
    tournaments = list(Tournament.objects.select_for_update().filter(gameplay_retired_at__isnull=True).order_by('pk'))
    if [t.pk for t in tournaments] != specification['tournament_ids']:
        raise ValidationError('Select every non-retired tournament explicitly; the selection has changed.')
    snapshots = {}
    for tournament in tournaments:
        verify_accounting(tournament)
        if tournament.status != 'finished' or tournament.ends_at > timezone.now():
            raise ValidationError(f'Tournament {tournament.pk}: settlement has not finished after its deadline.')
        receipt = TournamentRevenueTransfer.objects.filter(tournament=tournament).first()
        if not receipt:
            raise ValidationError(f'Tournament {tournament.pk}: record its revenue transfer before resetting gameplay.')
        snapshots[str(tournament.pk)] = {
            'title': tournament.title,
            'starts_at': tournament.starts_at.isoformat(),
            'ends_at': tournament.ends_at.isoformat(),
            'total_deposited': tournament.total_deposited,
            'total_withdrawn': tournament.total_withdrawn,
            'system_revenue': tournament.system_revenue,
            'revenue_transfer_id': receipt.pk,
            'source_sha256': receipt.source_sha256,
            'held_balances': held_balances(tournament),
            'money_entry_ids': list(tournament.money_entries.order_by('pk').values_list('pk', flat=True)),
        }
    verify_fund()
    result = {
        'applied': apply,
        'operation_key': str(operation_key),
        'retired_tournament_ids': specification['tournament_ids'],
        'financial_sources': snapshots,
    }
    if not apply:
        return result
    ids = specification['tournament_ids']
    deleted_mentions, _ = Notification.objects.filter(
        payload__notification_type=NotificationType.TRIBES_MENTION.value,
        payload__tournament_id__in=ids,
    ).delete()
    result['deleted_tribes_mentions'] = deleted_mentions
    deleted_contexts = 0
    for tournament_id in ids:
        removed, _ = GameAnalyticsContext.objects.filter(
            Q(key__startswith=f'tribes_queue:{tournament_id}:') | Q(key__startswith=f'tribes_player:{tournament_id}:')
        ).delete()
        deleted_contexts += removed
    result['deleted_gameplay_analytics_contexts'] = deleted_contexts
    Activity.objects.filter(tournament_id__in=ids).delete()
    DiplomacyReadReceipt.objects.filter(tournament_id__in=ids).delete()
    TournamentParticipant.objects.filter(tournament_id__in=ids).delete()
    # The additive plot schema can be installed before or after the reset. No tile
    # rows exist in old gameplay, but a rehearsal may have installed all migrations.
    try:
        plot_model = apps.get_model('tribes', 'PlotState')
    except LookupError:
        plot_model = None
    if plot_model and plot_model._meta.db_table in connection.introspection.table_names():
        plot_model.objects.filter(tournament_id__in=ids).delete()
    now = timezone.now()
    Tournament.objects.filter(pk__in=ids).update(state={}, gameplay_retired_at=now)
    # Restarts contain top-up movement receipts and cannot be removed with gameplay.
    result['preserved_restart_receipts'] = list(TournamentRestart.objects.order_by('pk').values_list('pk', flat=True))
    TribesTransition.objects.create(
        operation_key=operation_key, specification=specification, snapshot=snapshots, result=result
    )
    control.transition_completed = True
    control.save(update_fields=['transition_completed', 'modified_at'])
    return result


@transaction.atomic
def enable_tribes():
    _exclusive_gate()
    control = TribesControl.objects.select_for_update().get(pk=1)
    if not control.transition_completed or not TribesTransition.objects.exists():
        raise ValidationError('Complete and record the explicit Tribes transition before enabling new games.')
    try:
        plot_model = apps.get_model('tribes', 'PlotState')
    except LookupError as exc:
        raise ValidationError('Install the new gameplay schema before enabling Tribes.') from exc
    if plot_model._meta.db_table not in connection.introspection.table_names():
        raise ValidationError('Install the new gameplay schema before enabling Tribes.')
    verify_fund()
    control.writes_enabled = control.processing_enabled = True
    control.save()
    return {'writes_enabled': True, 'processing_enabled': True}
