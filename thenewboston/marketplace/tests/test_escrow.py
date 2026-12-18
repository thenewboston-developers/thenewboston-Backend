"""Funding, settlement and refunds: the money the marketplace holds is always backed and always accounted for."""

import uuid

import pytest
from django.db import IntegrityError, transaction
from django.test import override_settings
from rest_framework.exceptions import PermissionDenied, ValidationError

from thenewboston.marketplace import services
from thenewboston.marketplace.models import (
    BountyEscrow,
    BountyEvent,
    BountyLedgerEntry,
    BountyStatus,
    DisputeResolution,
    EscrowStatus,
    LedgerEntryType,
)
from thenewboston.wallets.models import Wallet

from .factories import (
    escrow_total,
    ledger_types,
    make_assigned,
    make_draft,
    make_open,
    make_submitted,
)


def test_publish_reserves_the_whole_reward(creator, creator_wallet):
    bounty = make_draft(creator, reward=250)

    bounty = services.publish(bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=1)

    creator_wallet.refresh_from_db()
    assert creator_wallet.balance == 750
    assert bounty.status == BountyStatus.OPEN
    assert bounty.published_at is not None
    escrow = BountyEscrow.objects.get(bounty=bounty)
    assert (escrow.amount, escrow.status, escrow.outstanding_amount) == (250, EscrowStatus.HELD, 250)
    assert escrow.funding_entry.entry_type == LedgerEntryType.FUNDING
    assert escrow.funding_entry.wallet == creator_wallet
    assert escrow.funding_entry.balance_delta == -250
    event = BountyEvent.objects.get(bounty=bounty, event_type='published')
    assert event.ledger_entry == escrow.funding_entry
    assert (event.from_status, event.to_status, event.actor) == (BountyStatus.DRAFT, BountyStatus.OPEN, creator)


def test_insufficient_balance_leaves_the_draft_and_wallet_untouched(creator, creator_wallet):
    bounty = make_draft(creator, reward=1001)

    with pytest.raises(ValidationError) as error:
        services.publish(bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=1)

    assert error.value.get_codes() == ['insufficient_balance']
    bounty.refresh_from_db()
    creator_wallet.refresh_from_db()
    assert bounty.status == BountyStatus.DRAFT
    assert creator_wallet.balance == 1000
    assert not BountyLedgerEntry.objects.exists()
    assert not BountyEscrow.objects.exists()


def test_publish_requires_a_tnb_wallet(creator, tnb_currency):
    bounty = make_draft(creator)

    with pytest.raises(ValidationError) as error:
        services.publish(bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=1)

    assert error.value.get_codes() == ['no_wallet']
    assert not BountyEscrow.objects.exists()


def test_failure_after_the_debit_rolls_back_everything(creator, creator_wallet, monkeypatch):
    bounty = make_draft(creator)

    def broken_escrow(**kwargs):
        raise IntegrityError('simulated failure after the wallet was debited')

    monkeypatch.setattr(BountyEscrow.objects, 'create', broken_escrow)
    with pytest.raises(IntegrityError):
        services.publish(bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=1)

    creator_wallet.refresh_from_db()
    bounty.refresh_from_db()
    assert creator_wallet.balance == 1000
    assert bounty.status == BountyStatus.DRAFT
    assert bounty.version == 1
    assert not BountyLedgerEntry.objects.exists()
    assert not BountyEvent.objects.filter(event_type='published').exists()


def test_failure_after_the_payout_rolls_back_everything(
    creator, creator_wallet, developer, developer_wallet, monkeypatch
):
    bounty = make_submitted(creator, developer)
    original_create = BountyEvent.objects.create

    def broken_event(**kwargs):
        if kwargs['event_type'] == 'approved':
            raise IntegrityError('simulated failure after the developer was credited')
        return original_create(**kwargs)

    monkeypatch.setattr(BountyEvent.objects, 'create', broken_event)
    with pytest.raises(IntegrityError):
        services.approve(bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version)

    developer_wallet.refresh_from_db()
    bounty.refresh_from_db()
    assert developer_wallet.balance == 100
    assert bounty.status == BountyStatus.SUBMITTED
    assert BountyEscrow.objects.get(bounty=bounty).status == EscrowStatus.HELD
    assert ledger_types(bounty) == [LedgerEntryType.FUNDING]


def test_approval_pays_the_developer_once(creator, creator_wallet, developer, developer_wallet):
    bounty = make_submitted(creator, developer)
    request_id = uuid.uuid4()

    bounty = services.approve(
        bounty_id=bounty.pk, actor=creator, request_id=request_id, expected_version=bounty.version
    )
    # A retry of the same request returns the same result and pays nothing more
    retried = services.approve(bounty_id=bounty.pk, actor=creator, request_id=request_id, expected_version=4)

    developer_wallet.refresh_from_db()
    assert developer_wallet.balance == 350
    assert retried.status == bounty.status == BountyStatus.COMPLETED
    assert ledger_types(bounty) == [LedgerEntryType.FUNDING, LedgerEntryType.PAYOUT]
    escrow = BountyEscrow.objects.get(bounty=bounty)
    assert (escrow.status, escrow.outstanding_amount) == (EscrowStatus.RELEASED, 0)
    assert escrow.settlement_entry.wallet == developer_wallet


def test_a_new_approval_request_after_completion_is_rejected(creator, creator_wallet, developer, developer_wallet):
    bounty = make_submitted(creator, developer)
    services.approve(bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version)

    with pytest.raises(services.StaleBounty):
        services.approve(bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version)
    with pytest.raises(services.MarketplaceConflict):
        services.approve(
            bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version + 1
        )

    developer_wallet.refresh_from_db()
    assert developer_wallet.balance == 350
    assert ledger_types(bounty) == [LedgerEntryType.FUNDING, LedgerEntryType.PAYOUT]


def test_reusing_a_request_id_for_another_request_is_a_conflict(creator, creator_wallet):
    first = make_draft(creator)
    second = make_draft(creator)
    request_id = uuid.uuid4()
    services.publish(bounty_id=first.pk, actor=creator, request_id=request_id, expected_version=1)

    with pytest.raises(services.RequestConflict):
        services.publish(bounty_id=second.pk, actor=creator, request_id=request_id, expected_version=1)
    with pytest.raises(services.RequestConflict):
        services.cancel(bounty_id=first.pk, actor=creator, request_id=request_id, expected_version=2)

    creator_wallet.refresh_from_db()
    assert creator_wallet.balance == 750


def test_conflicting_payload_with_the_same_request_id_is_a_conflict(creator, creator_wallet, developer):
    bounty = make_submitted(creator, developer)
    request_id = uuid.uuid4()
    services.request_revision(
        bounty_id=bounty.pk, actor=creator, request_id=request_id, expected_version=bounty.version, feedback='Add tests'
    )

    with pytest.raises(services.RequestConflict):
        services.request_revision(
            bounty_id=bounty.pk, actor=creator, request_id=request_id, expected_version=bounty.version, feedback='Other'
        )


def test_cancelling_an_open_bounty_refunds_the_creator(creator, creator_wallet, developer):
    bounty = make_open(creator)
    application = services.apply(
        bounty_id=bounty.pk,
        actor=developer,
        request_id=uuid.uuid4(),
        data={'proposal': 'Me', 'experience': '', 'links': [], 'estimated_days': 3},
    )

    bounty = services.cancel(
        bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version, reason='Done'
    )

    creator_wallet.refresh_from_db()
    application.refresh_from_db()
    assert creator_wallet.balance == 1000
    assert bounty.status == BountyStatus.CANCELLED
    assert bounty.closed_at is not None
    assert application.status == 'rejected'
    escrow = BountyEscrow.objects.get(bounty=bounty)
    assert escrow.status == EscrowStatus.REFUNDED
    assert escrow.settlement_entry.entry_type == LedgerEntryType.REFUND
    assert escrow.settlement_entry.wallet == creator_wallet


def test_cancelling_a_draft_moves_no_money(creator, creator_wallet):
    bounty = make_draft(creator)

    bounty = services.cancel(bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=1)

    assert bounty.status == BountyStatus.CANCELLED
    assert not BountyLedgerEntry.objects.exists()


@pytest.mark.parametrize('stage', ['assigned', 'submitted'])
def test_creator_cannot_cancel_after_a_developer_was_selected(creator, creator_wallet, developer, stage):
    bounty = (make_assigned if stage == 'assigned' else make_submitted)(creator, developer)

    with pytest.raises(services.MarketplaceConflict):
        services.cancel(bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version)

    assert BountyEscrow.objects.get(bounty=bounty).status == EscrowStatus.HELD


def test_abandoning_before_submission_refunds_the_creator(creator, creator_wallet, developer, developer_wallet):
    bounty = make_assigned(creator, developer)

    bounty = services.abandon(
        bounty_id=bounty.pk, actor=developer, request_id=uuid.uuid4(), expected_version=bounty.version, reason='Busy'
    )

    creator_wallet.refresh_from_db()
    developer_wallet.refresh_from_db()
    assert (creator_wallet.balance, developer_wallet.balance) == (1000, 100)
    assert bounty.status == BountyStatus.CANCELLED
    assert BountyEscrow.objects.get(bounty=bounty).status == EscrowStatus.REFUNDED


def test_work_cannot_be_abandoned_after_it_was_submitted(creator, creator_wallet, developer):
    bounty = make_submitted(creator, developer)

    with pytest.raises(services.MarketplaceConflict):
        services.abandon(bounty_id=bounty.pk, actor=developer, request_id=uuid.uuid4(), expected_version=bounty.version)


def test_a_dispute_preserves_the_escrow(creator, creator_wallet, developer, developer_wallet):
    bounty = make_submitted(creator, developer)

    bounty = services.dispute(
        bounty_id=bounty.pk, actor=developer, request_id=uuid.uuid4(), expected_version=bounty.version, reason='Ignored'
    )

    assert bounty.status == BountyStatus.DISPUTED
    assert bounty.timeout_at is None
    assert BountyEscrow.objects.get(bounty=bounty).outstanding_amount == 250
    for name in ('approve', 'abandon', 'cancel'):
        with pytest.raises((services.MarketplaceConflict, PermissionDenied)):
            getattr(services, name)(
                bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version
            )
    creator_wallet.refresh_from_db()
    developer_wallet.refresh_from_db()
    assert (creator_wallet.balance, developer_wallet.balance, escrow_total()) == (750, 100, 250)


@pytest.mark.parametrize(
    'resolution, status, creator_balance, developer_balance',
    [
        (DisputeResolution.RELEASE, BountyStatus.COMPLETED, 750, 350),
        (DisputeResolution.REFUND, BountyStatus.CANCELLED, 1000, 100),
    ],
)
def test_staff_resolution_settles_through_the_same_service(
    creator,
    creator_wallet,
    developer,
    developer_wallet,
    moderator,
    resolution,
    status,
    creator_balance,
    developer_balance,
):
    bounty = make_submitted(creator, developer)
    services.dispute(
        bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version, reason='Broken'
    )
    request_id = uuid.uuid4()

    for _ in range(2):  # a double-submitted admin form resolves once
        bounty = services.resolve_dispute(
            bounty_id=bounty.pk, actor=moderator, resolution=resolution, reason='Reviewed', request_id=request_id
        )

    creator_wallet.refresh_from_db()
    developer_wallet.refresh_from_db()
    assert bounty.status == status
    assert (creator_wallet.balance, developer_wallet.balance, escrow_total()) == (creator_balance, developer_balance, 0)
    assert len(ledger_types(bounty)) == 2
    assert bounty.dispute.resolved_by == moderator
    assert bounty.dispute.resolution == resolution


def test_resolution_requires_a_reason(creator, creator_wallet, developer, moderator):
    bounty = make_submitted(creator, developer)
    services.dispute(
        bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version, reason='x'
    )

    with pytest.raises(ValidationError):
        services.resolve_dispute(
            bounty_id=bounty.pk, actor=moderator, resolution='release', reason='  ', request_id=uuid.uuid4()
        )


@pytest.mark.parametrize('who', ['outsider', 'plain_staff', 'party_staff', 'inactive_moderator'])
def test_unauthorized_resolution_is_refused(creator, creator_wallet, developer, outsider, moderator, who):
    bounty = make_submitted(creator, developer)
    services.dispute(
        bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version, reason='x'
    )
    if who == 'plain_staff':
        outsider.is_staff = True
        outsider.save()
    actor = {'outsider': outsider, 'plain_staff': outsider, 'party_staff': creator, 'inactive_moderator': moderator}[
        who
    ]
    if who == 'party_staff':
        # Even staff with the permission cannot decide a dispute about their own bounty
        creator.is_staff = True
        creator.is_superuser = True
        creator.save()
    if who == 'inactive_moderator':
        moderator.is_active = False
        moderator.save()

    with pytest.raises(PermissionDenied):
        services.resolve_dispute(
            bounty_id=bounty.pk, actor=actor, resolution='release', reason='Mine now', request_id=uuid.uuid4()
        )

    assert BountyEscrow.objects.get(bounty=bounty).status == EscrowStatus.HELD


def test_publishing_can_be_paused_without_affecting_funded_bounties(
    creator, creator_wallet, developer, developer_wallet
):
    funded = make_submitted(creator, developer)
    draft = make_draft(creator)

    with override_settings(MARKETPLACE_PUBLISHING_ENABLED=False):
        with pytest.raises(services.PublishingPaused):
            services.publish(bounty_id=draft.pk, actor=creator, request_id=uuid.uuid4(), expected_version=1)
        services.approve(bounty_id=funded.pk, actor=creator, request_id=uuid.uuid4(), expected_version=funded.version)

    developer_wallet.refresh_from_db()
    assert developer_wallet.balance == 350


@override_settings(USE_ON_COMMIT_HOOK=True)
def test_wallet_updates_are_published_only_after_commit(
    creator, creator_wallet, monkeypatch, django_capture_on_commit_callbacks
):
    streamed = []
    monkeypatch.setattr(Wallet, 'stream', lambda self: streamed.append(self.balance))
    bounty = make_draft(creator)

    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        with transaction.atomic():
            services.publish(bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=1)
        assert streamed == []

    for callback in callbacks:
        callback()
    assert streamed == [750]


def test_stream_failure_after_commit_does_not_fail_the_payment(creator, creator_wallet, monkeypatch):
    def broken_stream(self):
        raise ConnectionError('redis is down')

    monkeypatch.setattr(Wallet, 'stream', broken_stream)
    bounty = make_draft(creator)

    services.publish(bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=1)

    creator_wallet.refresh_from_db()
    assert creator_wallet.balance == 750
