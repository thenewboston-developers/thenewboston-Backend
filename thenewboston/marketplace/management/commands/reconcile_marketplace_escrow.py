"""Check marketplace escrow against its receipts and the bounties' statuses. Read only: it repairs nothing.

Exits with status 1 when it finds a problem, so it can run from cron or a deployment check. Problems are for a person
to investigate; the services never rely on this command to keep money correct.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count, Q, Sum

from thenewboston.marketplace.models import (
    FUNDED_STATUSES,
    Bounty,
    BountyEscrow,
    BountyLedgerEntry,
    BountyStatus,
    EscrowStatus,
    LedgerEntryType,
)

CHUNK_SIZE = 500


def find_problems():
    """Yield a description of every inconsistency between bounties, escrows and ledger entries."""
    escrows = BountyEscrow.objects.select_related(
        'bounty', 'funding_entry__wallet', 'settlement_entry__wallet'
    ).order_by('pk')
    for escrow in escrows.iterator(chunk_size=CHUNK_SIZE):
        yield from _check_escrow(escrow)

    # Funded statuses must have escrow, and escrow must be held exactly while the bounty is unsettled
    unfunded = Bounty.objects.filter(status__in=FUNDED_STATUSES, escrow__isnull=True).values_list('pk', flat=True)
    for bounty_id in unfunded.iterator(chunk_size=CHUNK_SIZE):
        yield f'Bounty {bounty_id} is funded by status but has no escrow'
    never_published = Bounty.objects.filter(published_at__isnull=True, escrow__isnull=False).values_list(
        'pk', flat=True
    )
    for bounty_id in never_published.iterator(chunk_size=CHUNK_SIZE):
        yield f'Bounty {bounty_id} has escrow but was never published'

    # Every receipt belongs to an escrow, either as its funding or its settlement
    orphans = BountyLedgerEntry.objects.filter(funded_escrow__isnull=True, settled_escrow__isnull=True)
    for entry_id, bounty_id in orphans.values_list('pk', 'bounty_id').iterator(chunk_size=CHUNK_SIZE):
        yield f'Ledger entry {entry_id} of bounty {bounty_id} is not attached to an escrow'

    # Conservation: everything funded is still held, paid out, or refunded
    totals = BountyLedgerEntry.objects.aggregate(
        funded=Sum('amount', filter=Q(entry_type=LedgerEntryType.FUNDING), default=0),
        settled=Sum('amount', filter=~Q(entry_type=LedgerEntryType.FUNDING), default=0),
    )
    held = BountyEscrow.objects.filter(status=EscrowStatus.HELD).aggregate(total=Sum('amount', default=0))['total']
    if totals['funded'] != held + totals['settled']:
        yield (
            f'Totals do not balance: funded {totals["funded"]} != held {held} + paid out or refunded {totals["settled"]}'
        )
    duplicates = (
        BountyLedgerEntry.objects.values('bounty_id', 'entry_type').annotate(count=Count('id')).filter(count__gt=1)
    )
    for row in duplicates:
        yield f'Bounty {row["bounty_id"]} has {row["count"]} {row["entry_type"]} entries'


def _check_escrow(escrow):
    bounty = escrow.bounty
    funding = escrow.funding_entry
    label = f'Bounty {bounty.pk}'
    if funding.entry_type != LedgerEntryType.FUNDING or funding.bounty_id != bounty.pk:
        yield f'{label}: escrow funding entry {funding.pk} is not a funding receipt of this bounty'
    if funding.amount != escrow.amount:
        yield f'{label}: escrow holds {escrow.amount} but its funding receipt is for {funding.amount}'
    if funding.wallet.owner_id != bounty.creator_id or funding.wallet.currency_id != escrow.currency_id:
        yield f"{label}: funding receipt {funding.pk} did not debit the creator's wallet in the escrow currency"
    if escrow.amount != bounty.reward:
        yield f'{label}: escrow holds {escrow.amount} but the reward is {bounty.reward}'

    if escrow.status == EscrowStatus.HELD:
        if bounty.status not in FUNDED_STATUSES:
            yield f'{label}: status {bounty.status} is final but its escrow of {escrow.amount} is still held'
        return
    if bounty.status in FUNDED_STATUSES:
        yield f'{label}: status {bounty.status} is unsettled but its escrow was {escrow.status}'
    settlement = escrow.settlement_entry
    expected_type, recipient_id, expected_status = {
        EscrowStatus.RELEASED: (LedgerEntryType.PAYOUT, bounty.developer_id, BountyStatus.COMPLETED),
        EscrowStatus.REFUNDED: (LedgerEntryType.REFUND, bounty.creator_id, None),
    }[escrow.status]
    if settlement.entry_type != expected_type or settlement.bounty_id != bounty.pk:
        yield f'{label}: escrow is {escrow.status} but settlement entry {settlement.pk} is a {settlement.entry_type}'
    if settlement.amount != escrow.amount:
        yield f'{label}: settled {settlement.amount} from an escrow of {escrow.amount}'
    if settlement.wallet.owner_id != recipient_id or settlement.wallet.currency_id != escrow.currency_id:
        yield f'{label}: settlement entry {settlement.pk} credited the wrong wallet'
    if expected_status and bounty.status != expected_status:
        yield f'{label}: escrow was released but the bounty is {bounty.status}'
    if escrow.status == EscrowStatus.REFUNDED and bounty.status not in (BountyStatus.CANCELLED, BountyStatus.EXPIRED):
        yield f'{label}: escrow was refunded but the bounty is {bounty.status}'


class Command(BaseCommand):
    help = 'Report inconsistencies between marketplace escrow, receipts and bounty statuses (read only)'

    def handle(self, *args, **options):
        connection = transaction.get_connection()
        owns_transaction = not connection.in_atomic_block
        with transaction.atomic():
            if owns_transaction:
                # One snapshot, so payments made while the command runs cannot look like inconsistencies
                with connection.cursor() as cursor:
                    cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            problems = list(find_problems())
        for problem in problems:
            self.stderr.write(problem)
        if problems:
            raise CommandError(f'Found {len(problems)} marketplace escrow problem(s). Nothing was changed.')
        self.stdout.write(self.style.SUCCESS('Marketplace escrow is consistent.'))
