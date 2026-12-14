"""Every bounty state transition and every TNB movement of the marketplace.

Views, the Django admin and Celery tasks change bounties only through these functions. Each one runs in a transaction
and acquires row locks in this order, which no other code path reverses:

    1. the bounty (`Bounty`, ``FOR UPDATE``)
    2. its applications (`BountyApplication`), when the transition decides them
    3. its escrow (`BountyEscrow`)
    4. a single wallet (`Wallet`), last

Every mutation of a bounty starts by locking the bounty, so transitions of one bounty are serialized, and a transition
touches at most one wallet, so it cannot deadlock with exchange orders, games or transfers that spend the same wallet:
those also lock the wallet row before changing its balance. Wallet balances are `PositiveBigIntegerField`s, so the
database rejects any debit that would make one negative.

Idempotency: transition requests carry a `request_id` chosen by the client. The resulting `BountyEvent` stores it with
a fingerprint of the request. Retrying the same request returns the bounty as it is without repeating anything;
reusing the ID for a different request is a conflict. Requests also carry `expected_version`, the bounty version the
client saw, so actions taken on a stale screen are rejected instead of applied to a bounty that changed.
"""

import hashlib
import json
import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from thenewboston.currencies.models import Currency
from thenewboston.general.exceptions import ProgrammingError
from thenewboston.general.utils.database import apply_on_commit
from thenewboston.wallets.models import Wallet

from . import notifications
from .constants import (
    MAX_APPLICATION_WINDOW,
    MAX_DRAFTS_PER_CREATOR,
    MAX_PENDING_APPLICATIONS_PER_APPLICANT,
    MAX_REVISION_REQUESTS,
    MIN_APPLICATION_WINDOW,
    OVERDUE_WORK_GRACE,
    REVIEW_PERIOD,
    SELECTION_PERIOD,
)
from .models import (
    ApplicationStatus,
    Bounty,
    BountyApplication,
    BountyDispute,
    BountyEscrow,
    BountyEvent,
    BountyLedgerEntry,
    BountyStatus,
    BountySubmission,
    DisputeResolution,
    EscrowStatus,
    LedgerEntryType,
)

logger = logging.getLogger(__name__)

# The state machine. Each action below also checks who may take it; this table is the last word on what may follow what.
ALLOWED_TRANSITIONS = {
    BountyStatus.DRAFT: {BountyStatus.OPEN, BountyStatus.CANCELLED},
    BountyStatus.OPEN: {BountyStatus.IN_PROGRESS, BountyStatus.CANCELLED, BountyStatus.EXPIRED},
    # Cancelled from in progress only when the developer abandons the work before delivering anything
    BountyStatus.IN_PROGRESS: {BountyStatus.SUBMITTED, BountyStatus.DISPUTED, BountyStatus.CANCELLED},
    BountyStatus.SUBMITTED: {BountyStatus.REVISION_REQUESTED, BountyStatus.COMPLETED, BountyStatus.DISPUTED},
    BountyStatus.REVISION_REQUESTED: {BountyStatus.SUBMITTED, BountyStatus.DISPUTED},
    # Only staff resolve a dispute
    BountyStatus.DISPUTED: {BountyStatus.COMPLETED, BountyStatus.CANCELLED},
    BountyStatus.COMPLETED: set(),
    BountyStatus.CANCELLED: set(),
    BountyStatus.EXPIRED: set(),
}

DRAFT_FIELDS = (
    'title',
    'description',
    'acceptance_criteria',
    'additional_instructions',
    'category',
    'difficulty',
    'skills',
    'repository_url',
    'issue_url',
    'reward',
    'application_deadline',
    'work_duration_days',
)
APPLICATION_FIELDS = ('proposal', 'experience', 'links', 'estimated_days')
DISPUTABLE_STATUSES = (BountyStatus.IN_PROGRESS, BountyStatus.SUBMITTED, BountyStatus.REVISION_REQUESTED)
# A developer asked for a revision always has at least this long before the work counts as overdue
REVISION_WINDOW = timedelta(days=7)


class MarketplaceConflict(APIException):
    status_code = 409
    default_detail = 'This bounty changed. Refresh it before trying again.'
    default_code = 'conflict'


class StaleBounty(MarketplaceConflict):
    default_detail = 'This bounty changed since you loaded it. Refresh it before trying again.'
    default_code = 'stale_version'


class RequestConflict(MarketplaceConflict):
    default_detail = 'This request ID was already used for a different request.'
    default_code = 'request_id_conflict'


class PublishingPaused(APIException):
    status_code = 503
    default_detail = 'Publishing new bounties is paused. Existing bounties are not affected.'
    default_code = 'publishing_paused'


# Helpers


def fingerprint(action, target_id, data):
    canonical = json.dumps({'action': action, 'target': target_id, 'data': data}, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _lock_bounty(bounty_id):
    # `of=('self',)` keeps the lock on the bounty row even if a caller adds joins later
    try:
        return Bounty.objects.select_for_update(of=('self',)).get(pk=bounty_id)
    except Bounty.DoesNotExist as error:
        raise NotFound('Bounty not found.') from error


def _begin(bounty_id, actor, action, request_id, expected_version, data=None):
    """Lock the bounty and decide whether the request is new, a retry, or stale.

    Returns the locked bounty and the request fingerprint, or None as the fingerprint for a retry of a request that
    already succeeded, which the caller must answer without changing anything.
    """
    bounty = _lock_bounty(bounty_id)
    request_fingerprint = fingerprint(action, bounty.pk, data or {})
    if request_id is not None:
        previous = BountyEvent.objects.filter(actor=actor, request_id=request_id).only(
            'bounty_id', 'request_fingerprint'
        )
        if previous := previous.first():
            if previous.bounty_id != bounty.pk or previous.request_fingerprint != request_fingerprint:
                raise RequestConflict()
            return bounty, None
    if expected_version is not None and expected_version != bounty.version:
        raise StaleBounty()
    return bounty, request_fingerprint


def _transition(
    bounty,
    *,
    actor,
    event_type,
    to_status,
    request_id=None,
    request_fingerprint='',
    ledger_entry=None,
    metadata=None,
    now=None,
):
    from_status = bounty.status
    if to_status not in ALLOWED_TRANSITIONS[from_status]:
        raise ProgrammingError(f'Bounty transition {from_status} -> {to_status} is not allowed')
    now = now or timezone.now()
    bounty.status = to_status
    bounty.version += 1
    bounty.timeout_at = _timeout_for(bounty, now)
    if to_status in (BountyStatus.COMPLETED, BountyStatus.CANCELLED, BountyStatus.EXPIRED):
        bounty.closed_at = now
    bounty.save()
    return BountyEvent.objects.create(
        bounty=bounty,
        actor=actor,
        event_type=event_type,
        from_status=from_status,
        to_status=to_status,
        version=bounty.version,
        ledger_entry=ledger_entry,
        request_id=request_id,
        request_fingerprint=request_fingerprint,
        metadata=metadata or {},
    )


def _timeout_for(bounty, now):
    match bounty.status:
        case BountyStatus.OPEN:
            return bounty.application_deadline + SELECTION_PERIOD
        case BountyStatus.IN_PROGRESS:
            return bounty.work_deadline + OVERDUE_WORK_GRACE
        case BountyStatus.SUBMITTED:
            return now + REVIEW_PERIOD
        case BountyStatus.REVISION_REQUESTED:
            return max(bounty.work_deadline, now + REVISION_WINDOW) + OVERDUE_WORK_GRACE
    return None


def _require_creator(bounty, actor):
    if actor.pk != bounty.creator_id:
        raise PermissionDenied('Only the creator of this bounty can do this.')


def _require_developer(bounty, actor):
    if bounty.developer_id is None or actor.pk != bounty.developer_id:
        raise PermissionDenied('Only the developer working on this bounty can do this.')


def _require_status(bounty, statuses, message):
    if bounty.status not in statuses:
        raise MarketplaceConflict(message)


def _tnb_currency():
    currency = Currency.objects.filter(ticker=settings.DEFAULT_CURRENCY_TICKER).first()
    if currency is None:
        raise ValidationError('TNB is not configured yet.')
    return currency


def _publish_wallet(wallet):
    def publish():
        try:
            wallet.stream()
        except Exception:
            # The transaction already committed. The wallet page recovers the balance when it next loads.
            logger.exception('Could not publish marketplace wallet update for wallet %s', wallet.pk)

    apply_on_commit(publish)


def _validate_application_deadline(deadline, now):
    if deadline < now + MIN_APPLICATION_WINDOW:
        raise ValidationError({'application_deadline': ['The application deadline must be at least an hour away.']})
    if deadline > now + MAX_APPLICATION_WINDOW:
        raise ValidationError({'application_deadline': ['The application deadline must be within 90 days.']})


# Escrow. Only the functions in this section move TNB.


def _fund_escrow(bounty, actor):
    currency = _tnb_currency()
    wallet = Wallet.objects.select_for_update().filter(owner_id=actor.pk, currency=currency).first()
    if wallet is None:
        raise ValidationError('Create a TNB wallet before publishing a bounty.', code='no_wallet')
    if wallet.balance < bounty.reward:
        raise ValidationError(
            f'Publishing reserves the full reward of {bounty.reward:,} TNB, but your wallet holds {wallet.balance:,} TNB.',
            code='insufficient_balance',
        )
    # change_balance re-checks the balance, and the database rejects a negative one even if both checks were bypassed
    wallet.change_balance(-bounty.reward, should_stream=False)
    entry = BountyLedgerEntry.objects.create(
        bounty=bounty, wallet=wallet, entry_type=LedgerEntryType.FUNDING, amount=bounty.reward, actor=actor
    )
    BountyEscrow.objects.create(bounty=bounty, currency=currency, amount=bounty.reward, funding_entry=entry)
    _publish_wallet(wallet)
    return entry


def _settle_escrow(bounty, entry_type, actor):
    """Pay the escrowed reward to the developer, or refund it to the creator. Never both, never twice."""
    escrow = BountyEscrow.objects.select_for_update().get(bounty=bounty)
    if escrow.status != EscrowStatus.HELD:
        # Unreachable while the state machine holds; the unique settlement constraint is the final guard
        raise ProgrammingError(f'Escrow of bounty {bounty.pk} is already {escrow.status}')
    if entry_type == LedgerEntryType.PAYOUT:
        recipient_id, escrow_status = bounty.developer_id, EscrowStatus.RELEASED
    elif entry_type == LedgerEntryType.REFUND:
        recipient_id, escrow_status = bounty.creator_id, EscrowStatus.REFUNDED
    else:
        raise ProgrammingError(f'Unsupported settlement type {entry_type}')
    # The full currency object lets the wallet manager create deposit keys for a developer's first TNB wallet
    wallet, _ = Wallet.objects.get_or_create(owner_id=recipient_id, currency=escrow.currency, _for_update=True)
    wallet.change_balance(escrow.amount, should_stream=False)
    entry = BountyLedgerEntry.objects.create(
        bounty=bounty, wallet=wallet, entry_type=entry_type, amount=escrow.amount, actor=actor
    )
    escrow.status = escrow_status
    escrow.settlement_entry = entry
    escrow.save()
    _publish_wallet(wallet)
    return entry


# Drafts


@transaction.atomic
def create_draft(*, actor, request_id, data):
    # Serializes one member's drafts, so a retry racing the original cannot create two and the cap holds
    type(actor).objects.select_for_update(no_key=True).get(pk=actor.pk)
    if existing := Bounty.objects.filter(creator=actor, request_id=request_id).first():
        if any(getattr(existing, field) != value for field, value in data.items()):
            raise RequestConflict()
        return existing
    if Bounty.objects.filter(creator=actor, status=BountyStatus.DRAFT).count() >= MAX_DRAFTS_PER_CREATOR:
        raise ValidationError(f'You can keep up to {MAX_DRAFTS_PER_CREATOR} drafts. Publish or cancel one first.')
    _validate_application_deadline(data['application_deadline'], timezone.now())
    bounty = Bounty.objects.create(creator=actor, request_id=request_id, **data)
    BountyEvent.objects.create(
        bounty=bounty,
        actor=actor,
        event_type='created',
        from_status=BountyStatus.DRAFT,
        to_status=BountyStatus.DRAFT,
        version=bounty.version,
    )
    return bounty


@transaction.atomic
def update_draft(*, bounty_id, actor, data):
    """Only drafts can be edited. Once a bounty is published its terms are fixed, so applicants see what they get."""
    bounty = _lock_bounty(bounty_id)
    _require_creator(bounty, actor)
    _require_status(bounty, [BountyStatus.DRAFT], 'Only drafts can be edited. Published bounties keep their terms.')
    if 'application_deadline' in data:
        _validate_application_deadline(data['application_deadline'], timezone.now())
    for field, value in data.items():
        setattr(bounty, field, value)
    bounty.save()
    return bounty


@transaction.atomic
def publish(*, bounty_id, actor, request_id, expected_version):
    """Reserve the whole reward from the creator's wallet and open the bounty for applications."""
    bounty, request_fingerprint = _begin(bounty_id, actor, 'publish', request_id, expected_version)
    if request_fingerprint is None:
        return bounty
    _require_creator(bounty, actor)
    _require_status(bounty, [BountyStatus.DRAFT], 'This bounty was already published.')
    if not settings.MARKETPLACE_PUBLISHING_ENABLED:
        raise PublishingPaused()
    now = timezone.now()
    _validate_application_deadline(bounty.application_deadline, now)
    entry = _fund_escrow(bounty, actor)
    bounty.published_at = now
    _transition(
        bounty,
        actor=actor,
        event_type='published',
        to_status=BountyStatus.OPEN,
        request_id=request_id,
        request_fingerprint=request_fingerprint,
        ledger_entry=entry,
        metadata={'reward': bounty.reward},
        now=now,
    )
    return bounty


@transaction.atomic
def cancel(*, bounty_id, actor, request_id, expected_version, reason=''):
    """Withdraw a draft, or an open bounty nobody was selected for, refunding its whole reward to the creator.

    Once a developer is selected the creator cannot cancel; a disagreement goes to staff as a dispute.
    """
    data = {'reason': reason}
    bounty, request_fingerprint = _begin(bounty_id, actor, 'cancel', request_id, expected_version, data)
    if request_fingerprint is None:
        return bounty
    _require_creator(bounty, actor)
    _require_status(
        bounty,
        [BountyStatus.DRAFT, BountyStatus.OPEN],
        'A bounty with a selected developer cannot be cancelled. Open a dispute if the work cannot be completed.',
    )
    entry = None
    rejected = []
    if bounty.status == BountyStatus.OPEN:
        rejected = _reject_pending_applications(bounty)
        entry = _settle_escrow(bounty, LedgerEntryType.REFUND, actor)
    _transition(
        bounty,
        actor=actor,
        event_type='cancelled',
        to_status=BountyStatus.CANCELLED,
        request_id=request_id,
        request_fingerprint=request_fingerprint,
        ledger_entry=entry,
        metadata=data,
    )
    for application in rejected:
        notifications.bounty_closed(application.applicant_id, bounty, actor)
    return bounty


# Applications


def accepts_applications(bounty, now=None):
    return bounty.status == BountyStatus.OPEN and (now or timezone.now()) < bounty.application_deadline


@transaction.atomic
def apply(*, bounty_id, actor, request_id, data):
    bounty = _lock_bounty(bounty_id)
    if existing := BountyApplication.objects.filter(applicant=actor, request_id=request_id).first():
        if existing.bounty_id != bounty.pk or any(getattr(existing, field) != data[field] for field in data):
            raise RequestConflict()
        return existing
    if actor.pk == bounty.creator_id:
        raise PermissionDenied('You cannot apply to your own bounty.')
    if not accepts_applications(bounty):
        raise MarketplaceConflict('This bounty is not accepting applications.')
    if not BountyEscrow.objects.filter(bounty=bounty, status=EscrowStatus.HELD).exists():
        # Unreachable while the state machine holds: an open bounty is always funded
        raise ProgrammingError(f'Open bounty {bounty.pk} has no escrow')
    previous = BountyApplication.objects.filter(bounty=bounty, applicant=actor).values_list('status', flat=True)
    if ApplicationStatus.REJECTED in previous:
        raise ValidationError('The creator already declined your application to this bounty.', code='rejected')
    if ApplicationStatus.PENDING in previous or ApplicationStatus.ACCEPTED in previous:
        raise ValidationError('You already applied to this bounty.', code='duplicate_application')
    pending = BountyApplication.objects.filter(applicant=actor, status=ApplicationStatus.PENDING).count()
    if pending >= MAX_PENDING_APPLICATIONS_PER_APPLICANT:
        raise ValidationError(
            f'You can have up to {MAX_PENDING_APPLICATIONS_PER_APPLICANT} pending applications. Withdraw one first.'
        )
    application = BountyApplication.objects.create(bounty=bounty, applicant=actor, request_id=request_id, **data)
    notifications.application_received(bounty, application, actor)
    return application


def _lock_application(bounty, application_id):
    application = BountyApplication.objects.select_for_update().filter(pk=application_id, bounty=bounty).first()
    if application is None:
        raise NotFound('Application not found.')
    return application


@transaction.atomic
def withdraw_application(*, bounty_id, application_id, actor):
    bounty = _lock_bounty(bounty_id)
    application = _lock_application(bounty, application_id)
    if application.applicant_id != actor.pk:
        raise PermissionDenied('Only the applicant can withdraw an application.')
    if application.status == ApplicationStatus.WITHDRAWN:
        return application
    if application.status != ApplicationStatus.PENDING:
        raise MarketplaceConflict(f'This application was already {application.status}.')
    application.status = ApplicationStatus.WITHDRAWN
    application.decided_at = timezone.now()
    application.save()
    return application


@transaction.atomic
def reject_application(*, bounty_id, application_id, actor):
    bounty = _lock_bounty(bounty_id)
    _require_creator(bounty, actor)
    application = _lock_application(bounty, application_id)
    if application.status == ApplicationStatus.REJECTED:
        return application
    if application.status != ApplicationStatus.PENDING:
        raise MarketplaceConflict(f'This application was already {application.status}.')
    application.status = ApplicationStatus.REJECTED
    application.decided_at = timezone.now()
    application.save()
    notifications.application_rejected(bounty, application, actor)
    return application


def _reject_pending_applications(bounty):
    pending = list(
        BountyApplication.objects.select_for_update().filter(bounty=bounty, status=ApplicationStatus.PENDING)
    )
    now = timezone.now()
    for application in pending:
        application.status = ApplicationStatus.REJECTED
        application.decided_at = now
    BountyApplication.objects.bulk_update(pending, ['status', 'decided_at', 'modified_date'])
    return pending


@transaction.atomic
def accept_application(*, bounty_id, application_id, actor, request_id, expected_version):
    """Select the developer. The reward stays in escrow; the terms they accepted are recorded with the event."""
    data = {'application_id': application_id}
    bounty, request_fingerprint = _begin(bounty_id, actor, 'accept_application', request_id, expected_version, data)
    if request_fingerprint is None:
        return bounty
    _require_creator(bounty, actor)
    _require_status(bounty, [BountyStatus.OPEN], 'A developer was already selected for this bounty.')
    application = _lock_application(bounty, application_id)
    if application.status != ApplicationStatus.PENDING:
        raise MarketplaceConflict(f'This application was {application.status}.')
    now = timezone.now()
    application.status = ApplicationStatus.ACCEPTED
    application.decided_at = now
    application.save()
    rejected = _reject_pending_applications(bounty)
    bounty.developer_id = application.applicant_id
    bounty.assigned_at = now
    bounty.work_deadline = now + timedelta(days=bounty.work_duration_days)
    _transition(
        bounty,
        actor=actor,
        event_type='developer_selected',
        to_status=BountyStatus.IN_PROGRESS,
        request_id=request_id,
        request_fingerprint=request_fingerprint,
        # The scope the developer agreed to, kept with the audit trail for dispute review
        metadata={
            'application_id': application.pk,
            'developer_id': application.applicant_id,
            'reward': bounty.reward,
            'acceptance_criteria': bounty.acceptance_criteria,
            'work_deadline': bounty.work_deadline.isoformat(),
        },
        now=now,
    )
    notifications.application_accepted(bounty, application, actor)
    for other in rejected:
        notifications.application_rejected(bounty, other, actor)
    return bounty


# Work


@transaction.atomic
def submit_work(*, bounty_id, actor, request_id, expected_version, data):
    bounty, request_fingerprint = _begin(bounty_id, actor, 'submit', request_id, expected_version, data)
    if request_fingerprint is None:
        return bounty
    _require_developer(bounty, actor)
    _require_status(
        bounty,
        [BountyStatus.IN_PROGRESS, BountyStatus.REVISION_REQUESTED],
        'Work can be submitted while the bounty is in progress or a revision was requested.',
    )
    now = timezone.now()
    number = BountySubmission.objects.filter(bounty=bounty).count() + 1
    submission = BountySubmission.objects.create(bounty=bounty, developer=actor, number=number, **data)
    bounty.submitted_at = now
    _transition(
        bounty,
        actor=actor,
        event_type='work_submitted',
        to_status=BountyStatus.SUBMITTED,
        request_id=request_id,
        request_fingerprint=request_fingerprint,
        metadata={'submission_id': submission.pk, 'number': number},
        now=now,
    )
    notifications.work_submitted(bounty, submission, actor)
    return bounty


@transaction.atomic
def request_revision(*, bounty_id, actor, request_id, expected_version, feedback):
    data = {'feedback': feedback}
    bounty, request_fingerprint = _begin(bounty_id, actor, 'request_revision', request_id, expected_version, data)
    if request_fingerprint is None:
        return bounty
    _require_creator(bounty, actor)
    _require_status(bounty, [BountyStatus.SUBMITTED], 'There is no submitted work waiting for your review.')
    revisions = BountySubmission.objects.filter(bounty=bounty, revision_requested_at__isnull=False).count()
    if revisions >= MAX_REVISION_REQUESTS:
        raise ValidationError(
            f'You already requested {MAX_REVISION_REQUESTS} revisions. Approve the work or open a dispute.',
            code='revision_limit',
        )
    now = timezone.now()
    submission = BountySubmission.objects.select_for_update().filter(bounty=bounty).order_by('-number').first()
    submission.revision_feedback = feedback
    submission.revision_requested_at = now
    submission.save()
    _transition(
        bounty,
        actor=actor,
        event_type='revision_requested',
        to_status=BountyStatus.REVISION_REQUESTED,
        request_id=request_id,
        request_fingerprint=request_fingerprint,
        metadata={'submission_id': submission.pk, 'number': submission.number},
        now=now,
    )
    notifications.revision_requested(bounty, actor)
    return bounty


@transaction.atomic
def approve(*, bounty_id, actor, request_id, expected_version):
    """Accept the submitted work and pay the escrowed reward to the developer, in one transaction."""
    bounty, request_fingerprint = _begin(bounty_id, actor, 'approve', request_id, expected_version)
    if request_fingerprint is None:
        return bounty
    _require_creator(bounty, actor)
    _require_status(bounty, [BountyStatus.SUBMITTED], 'There is no submitted work waiting for your approval.')
    entry = _settle_escrow(bounty, LedgerEntryType.PAYOUT, actor)
    _transition(
        bounty,
        actor=actor,
        event_type='approved',
        to_status=BountyStatus.COMPLETED,
        request_id=request_id,
        request_fingerprint=request_fingerprint,
        ledger_entry=entry,
        metadata={'amount': entry.amount},
    )
    notifications.bounty_completed(bounty.developer_id, bounty, actor, entry.amount)
    return bounty


@transaction.atomic
def abandon(*, bounty_id, actor, request_id, expected_version, reason=''):
    """The developer gives the work up before delivering anything. The creator gets the whole reward back."""
    data = {'reason': reason}
    bounty, request_fingerprint = _begin(bounty_id, actor, 'abandon', request_id, expected_version, data)
    if request_fingerprint is None:
        return bounty
    _require_developer(bounty, actor)
    _require_status(
        bounty,
        [BountyStatus.IN_PROGRESS],
        'Work can be abandoned only before anything was submitted. Open a dispute instead.',
    )
    entry = _settle_escrow(bounty, LedgerEntryType.REFUND, actor)
    _transition(
        bounty,
        actor=actor,
        event_type='abandoned',
        to_status=BountyStatus.CANCELLED,
        request_id=request_id,
        request_fingerprint=request_fingerprint,
        ledger_entry=entry,
        metadata=data,
    )
    notifications.assignment_abandoned(bounty, actor, entry.amount)
    return bounty


# Disputes


def _open_dispute(bounty, *, actor, reason, event_type, request_id=None, request_fingerprint=''):
    BountyDispute.objects.create(bounty=bounty, opened_by=actor, reason=reason, previous_status=bounty.status)
    return _transition(
        bounty,
        actor=actor,
        event_type=event_type,
        to_status=BountyStatus.DISPUTED,
        request_id=request_id,
        request_fingerprint=request_fingerprint,
        metadata={'reason': reason},
    )


@transaction.atomic
def dispute(*, bounty_id, actor, request_id, expected_version, reason):
    """Either party freezes the escrowed reward until staff decide who receives it."""
    data = {'reason': reason}
    bounty, request_fingerprint = _begin(bounty_id, actor, 'dispute', request_id, expected_version, data)
    if request_fingerprint is None:
        return bounty
    if actor.pk not in (bounty.creator_id, bounty.developer_id):
        raise PermissionDenied('Only the creator or the developer of this bounty can open a dispute.')
    _require_status(bounty, DISPUTABLE_STATUSES, 'Only bounties with a selected developer can be disputed.')
    _open_dispute(
        bounty,
        actor=actor,
        reason=reason,
        event_type='dispute_opened',
        request_id=request_id,
        request_fingerprint=request_fingerprint,
    )
    counterparty_id = bounty.developer_id if actor.pk == bounty.creator_id else bounty.creator_id
    notifications.dispute_opened(counterparty_id, bounty, actor)
    return bounty


def can_resolve_disputes(user):
    return bool(user and user.is_active and user.is_staff and user.has_perm('marketplace.resolve_bountydispute'))


@transaction.atomic
def resolve_dispute(*, bounty_id, actor, resolution, reason, request_id):
    """Staff decide a dispute: release the reward to the developer or refund it to the creator.

    This is the only way a disputed bounty's escrow moves. It goes through the same settlement code as an approval.
    """
    if not can_resolve_disputes(actor):
        raise PermissionDenied('Only staff with the dispute resolution permission can resolve disputes.')
    reason = (reason or '').strip()
    if not reason:
        raise ValidationError({'reason': ['Record why the dispute was resolved this way.']})
    if resolution not in DisputeResolution.values:
        raise ValidationError({'resolution': ['Choose to release the reward or refund it.']})
    data = {'resolution': resolution, 'reason': reason}
    bounty, request_fingerprint = _begin(bounty_id, actor, 'resolve_dispute', request_id, None, data)
    if request_fingerprint is None:
        return bounty
    if actor.pk in (bounty.creator_id, bounty.developer_id):
        raise PermissionDenied('Staff cannot resolve a dispute about their own bounty.')
    _require_status(bounty, [BountyStatus.DISPUTED], 'This bounty is not disputed.')
    bounty_dispute = BountyDispute.objects.select_for_update().get(bounty=bounty)
    if resolution == DisputeResolution.RELEASE:
        entry = _settle_escrow(bounty, LedgerEntryType.PAYOUT, actor)
        to_status = BountyStatus.COMPLETED
    else:
        entry = _settle_escrow(bounty, LedgerEntryType.REFUND, actor)
        to_status = BountyStatus.CANCELLED
    now = timezone.now()
    bounty_dispute.resolution = resolution
    bounty_dispute.resolution_reason = reason
    bounty_dispute.resolved_by = actor
    bounty_dispute.resolved_at = now
    bounty_dispute.save()
    _transition(
        bounty,
        actor=actor,
        event_type='dispute_resolved',
        to_status=to_status,
        request_id=request_id,
        request_fingerprint=request_fingerprint,
        ledger_entry=entry,
        metadata=data,
        now=now,
    )
    notifications.dispute_resolved(bounty, actor, resolution, entry.amount)
    return bounty


# Timeouts


@transaction.atomic
def process_timeout(bounty_id, now=None):
    """Act on a bounty whose timeout passed. Safe to run any number of times, from any number of workers.

    An open bounty nobody was selected for expires and is refunded. Assigned work that stalled goes to staff as a
    dispute: the system never pays or refunds assigned work on its own.
    Returns the event recorded, or None when there was nothing to do.
    """
    now = now or timezone.now()
    bounty = _lock_bounty(bounty_id)
    if bounty.timeout_at is None or bounty.timeout_at > now:
        return None
    if bounty.status == BountyStatus.OPEN:
        rejected = _reject_pending_applications(bounty)
        entry = _settle_escrow(bounty, LedgerEntryType.REFUND, None)
        event = _transition(
            bounty, actor=None, event_type='expired', to_status=BountyStatus.EXPIRED, ledger_entry=entry, now=now
        )
        notifications.bounty_expired(bounty, entry.amount)
        for application in rejected:
            notifications.bounty_closed(application.applicant_id, bounty, None)
        return event
    if bounty.status == BountyStatus.SUBMITTED:
        reason = 'The creator did not review the submitted work in time. Staff will review it.'
        event_type = 'review_timed_out'
    elif bounty.status in (BountyStatus.IN_PROGRESS, BountyStatus.REVISION_REQUESTED):
        reason = 'The work is overdue. Staff will review the bounty.'
        event_type = 'work_overdue'
    else:
        raise ProgrammingError(f'Bounty {bounty.pk} in status {bounty.status} has a timeout')
    event = _open_dispute(bounty, actor=None, reason=reason, event_type=event_type)
    notifications.dispute_opened(bounty.creator_id, bounty, None)
    notifications.dispute_opened(bounty.developer_id, bounty, None)
    return event


# What the current member may do, for the interface. The services above enforce the same rules on every request.


def permitted_actions(bounty, user, viewer_application=None, now=None):
    if not (user and user.is_authenticated):
        return ['apply'] if accepts_applications(bounty, now) else []
    actions = []
    is_creator = user.pk == bounty.creator_id
    is_developer = bounty.developer_id is not None and user.pk == bounty.developer_id
    status = bounty.status
    if is_creator:
        if status == BountyStatus.DRAFT:
            actions += ['edit', 'publish', 'cancel']
        elif status == BountyStatus.OPEN:
            actions += ['cancel', 'accept_application', 'reject_application']
        elif status == BountyStatus.SUBMITTED:
            actions += ['approve', 'request_revision']
    if is_developer:
        if status in (BountyStatus.IN_PROGRESS, BountyStatus.REVISION_REQUESTED):
            actions.append('submit')
        if status == BountyStatus.IN_PROGRESS:
            actions.append('abandon')
    if (is_creator or is_developer) and status in DISPUTABLE_STATUSES:
        actions.append('dispute')
    if not is_creator and accepts_applications(bounty, now):
        if viewer_application is None or viewer_application.status == ApplicationStatus.WITHDRAWN:
            actions.append('apply')
    if viewer_application is not None and viewer_application.status == ApplicationStatus.PENDING:
        actions.append('withdraw_application')
    return actions
