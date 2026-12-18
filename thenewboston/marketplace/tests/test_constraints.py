"""The database itself refuses states that would break escrow, even if the service checks were bypassed."""

import uuid

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from thenewboston.marketplace.models import (
    ApplicationStatus,
    Bounty,
    BountyApplication,
    BountyDispute,
    BountyEscrow,
    BountyLedgerEntry,
    BountyStatus,
    EscrowStatus,
    LedgerEntryType,
)

from .factories import make_application, make_draft, make_open, make_submitted


def refused(callback):
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            callback()


def test_a_bounty_is_funded_once(creator, creator_wallet):
    bounty = make_open(creator)

    refused(
        lambda: BountyLedgerEntry.objects.create(
            bounty=bounty, wallet=creator_wallet, entry_type=LedgerEntryType.FUNDING, amount=250
        )
    )


def test_a_reward_is_never_both_paid_and_refunded(creator, creator_wallet, developer, developer_wallet):
    bounty = make_submitted(creator, developer)
    BountyLedgerEntry.objects.create(
        bounty=bounty, wallet=developer_wallet, entry_type=LedgerEntryType.PAYOUT, amount=1
    )

    for entry_type, wallet in ((LedgerEntryType.PAYOUT, developer_wallet), (LedgerEntryType.REFUND, creator_wallet)):
        refused(
            lambda entry_type=entry_type, wallet=wallet: BountyLedgerEntry.objects.create(
                bounty=bounty, wallet=wallet, entry_type=entry_type, amount=1
            )
        )


def test_escrow_needs_a_funding_receipt_and_a_settlement_to_be_released(creator, creator_wallet, tnb_currency):
    bounty = make_draft(creator)
    refused(lambda: BountyEscrow.objects.create(bounty=bounty, currency=tnb_currency, amount=250))

    funded = make_open(creator)
    refused(lambda: BountyEscrow.objects.filter(bounty=funded).update(status=EscrowStatus.RELEASED))


@pytest.mark.parametrize('amount', [0, 1_000_000_001])
def test_amounts_are_bounded(creator, creator_wallet, amount):
    bounty = make_open(creator)

    refused(lambda: Bounty.objects.filter(pk=bounty.pk).update(reward=amount))
    refused(
        lambda: BountyLedgerEntry.objects.create(
            bounty=bounty, wallet=creator_wallet, entry_type=LedgerEntryType.REFUND, amount=amount
        )
    )


def test_wallets_cannot_go_negative(creator_wallet):
    refused(lambda: type(creator_wallet).objects.filter(pk=creator_wallet.pk).update(balance=-1))


def test_one_accepted_application_per_bounty(creator, creator_wallet, developer, outsider):
    bounty = make_open(creator)
    first = make_application(bounty, developer)
    second = make_application(bounty, outsider)
    BountyApplication.objects.filter(pk=first.pk).update(status=ApplicationStatus.ACCEPTED)

    refused(lambda: BountyApplication.objects.filter(pk=second.pk).update(status=ApplicationStatus.ACCEPTED))


def test_one_active_application_per_member(creator, creator_wallet, developer):
    bounty = make_open(creator)
    make_application(bounty, developer)

    refused(
        lambda: BountyApplication.objects.create(
            bounty=bounty, applicant=developer, request_id=uuid.uuid4(), proposal='Again', estimated_days=1
        )
    )


def test_status_and_assignment_stay_consistent(creator, creator_wallet, developer):
    bounty = make_open(creator)

    # Work cannot start without a developer and a deadline
    refused(lambda: Bounty.objects.filter(pk=bounty.pk).update(status=BountyStatus.IN_PROGRESS))
    # Nobody is assigned their own bounty
    refused(lambda: Bounty.objects.filter(pk=bounty.pk).update(developer=creator))
    # A final status needs a closing time, and a funded one a timeout
    refused(lambda: Bounty.objects.filter(pk=bounty.pk).update(status=BountyStatus.CANCELLED, timeout_at=None))
    refused(lambda: Bounty.objects.filter(pk=bounty.pk).update(timeout_at=None))
    # A published status cannot lose its publication
    refused(lambda: Bounty.objects.filter(pk=bounty.pk).update(published_at=None))
    assert developer


def test_a_dispute_is_resolved_completely_or_not_at_all(creator, creator_wallet, developer, moderator):
    bounty = make_submitted(creator, developer)
    dispute = BountyDispute.objects.create(bounty=bounty, reason='x', previous_status=BountyStatus.SUBMITTED)

    refused(lambda: BountyDispute.objects.filter(pk=dispute.pk).update(resolution='release'))
    refused(
        lambda: BountyDispute.objects.filter(pk=dispute.pk).update(
            resolution='release', resolved_by=moderator, resolved_at=timezone.now(), resolution_reason=''
        )
    )
