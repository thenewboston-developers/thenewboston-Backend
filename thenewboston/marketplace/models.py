"""Developer marketplace: fixed-price TNB bounties with escrow.

Money moves only through `services.py`. Database constraints, not just Python checks, guarantee that a bounty is funded
once, settled at most once (paid or refunded, never both), and that only one application is accepted.
"""

from django.contrib.postgres.indexes import GinIndex
from django.db import models
from django.db.models import Q

from thenewboston.general.models import CreatedModified

from .constants import MAX_REWARD, TITLE_MAX_LENGTH, URL_MAX_LENGTH


class BountyStatus(models.TextChoices):
    DRAFT = 'draft', 'Draft'
    OPEN = 'open', 'Open'
    IN_PROGRESS = 'in_progress', 'In progress'
    SUBMITTED = 'submitted', 'Submitted'
    REVISION_REQUESTED = 'revision_requested', 'Revision requested'
    COMPLETED = 'completed', 'Completed'
    CANCELLED = 'cancelled', 'Cancelled'
    EXPIRED = 'expired', 'Expired'
    DISPUTED = 'disputed', 'Disputed'


# A developer works on the bounty in these statuses; the reward stays in escrow throughout
ASSIGNED_STATUSES = (
    BountyStatus.IN_PROGRESS,
    BountyStatus.SUBMITTED,
    BountyStatus.REVISION_REQUESTED,
    BountyStatus.DISPUTED,
)
# The reward is held in escrow in exactly these statuses
FUNDED_STATUSES = (BountyStatus.OPEN, *ASSIGNED_STATUSES)
TERMINAL_STATUSES = (BountyStatus.COMPLETED, BountyStatus.CANCELLED, BountyStatus.EXPIRED)
# Statuses with a timeout. A dispute waits for staff, however long that takes.
TIMED_STATUSES = (
    BountyStatus.OPEN,
    BountyStatus.IN_PROGRESS,
    BountyStatus.SUBMITTED,
    BountyStatus.REVISION_REQUESTED,
)


class BountyCategory(models.TextChoices):
    BACKEND = 'backend', 'Backend development'
    FRONTEND = 'frontend', 'Frontend development'
    FULL_STACK = 'full_stack', 'Full-stack development'
    MOBILE = 'mobile', 'Mobile development'
    DEVOPS = 'devops', 'DevOps'
    TESTING = 'testing', 'Testing and QA'
    DOCUMENTATION = 'documentation', 'Documentation'
    DESIGN = 'design', 'UI/UX design'
    SECURITY = 'security', 'Security'
    BUG_FIX = 'bug_fix', 'Bug fixes'
    OPEN_SOURCE = 'open_source', 'Open-source contributions'


class BountyDifficulty(models.TextChoices):
    BEGINNER = 'beginner', 'Beginner'
    INTERMEDIATE = 'intermediate', 'Intermediate'
    ADVANCED = 'advanced', 'Advanced'
    EXPERT = 'expert', 'Expert'


class Bounty(CreatedModified):
    creator = models.ForeignKey('users.User', on_delete=models.PROTECT, related_name='created_bounties')
    # The selected developer. It stays set after a terminal transition so the history shows who did the work.
    developer = models.ForeignKey(
        'users.User', on_delete=models.PROTECT, related_name='assigned_bounties', null=True, blank=True
    )
    # Makes creating a draft safe to retry
    request_id = models.UUIDField()

    title = models.CharField(max_length=TITLE_MAX_LENGTH)
    description = models.TextField()
    acceptance_criteria = models.TextField()
    additional_instructions = models.TextField(blank=True)
    category = models.CharField(max_length=16, choices=BountyCategory.choices)
    difficulty = models.CharField(max_length=16, choices=BountyDifficulty.choices)
    # Lowercase technology names such as "django" or "react", for filtering
    skills = models.JSONField(default=list, blank=True)
    repository_url = models.URLField(max_length=URL_MAX_LENGTH, blank=True)
    issue_url = models.URLField(max_length=URL_MAX_LENGTH, blank=True)

    reward = models.PositiveBigIntegerField()
    status = models.CharField(max_length=20, choices=BountyStatus.choices, default=BountyStatus.DRAFT)
    # Incremented by every status transition. Actions send the version they saw, so stale screens cannot act.
    version = models.PositiveIntegerField(default=1)

    application_deadline = models.DateTimeField()
    work_duration_days = models.PositiveSmallIntegerField()

    published_at = models.DateTimeField(null=True, blank=True)
    assigned_at = models.DateTimeField(null=True, blank=True)
    # Fixed when the developer is assigned: assigned_at + work_duration_days
    work_deadline = models.DateTimeField(null=True, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    # When the periodic sweep acts if nobody does first: an open bounty expires and is refunded, and assigned work that
    # stalls goes to staff as a dispute. Set by every transition into a status that can time out, null otherwise.
    timeout_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name_plural = 'Bounties'
        ordering = ['-created_date']
        indexes = [
            models.Index(fields=['timeout_at'], condition=Q(timeout_at__isnull=False), name='bounty_timeout'),
            models.Index(fields=['status', '-created_date'], name='bounty_status_created'),
            models.Index(fields=['status', 'reward'], name='bounty_status_reward'),
            models.Index(fields=['status', 'application_deadline'], name='bounty_status_deadline'),
            models.Index(fields=['category', 'status'], name='bounty_category_status'),
            GinIndex(fields=['skills'], name='bounty_skills'),
        ]
        constraints = [
            models.UniqueConstraint(fields=['creator', 'request_id'], name='bounty_create_request_once'),
            models.CheckConstraint(condition=Q(reward__gte=1, reward__lte=MAX_REWARD), name='bounty_reward_range'),
            models.CheckConstraint(condition=Q(version__gte=1), name='bounty_version_positive'),
            models.CheckConstraint(condition=~Q(developer=models.F('creator')), name='bounty_no_self_assignment'),
            models.CheckConstraint(
                condition=~Q(status__in=[BountyStatus.DRAFT, BountyStatus.OPEN]) | Q(developer__isnull=True),
                name='bounty_unassigned_before_work',
            ),
            models.CheckConstraint(
                condition=~Q(status__in=[*ASSIGNED_STATUSES, BountyStatus.COMPLETED])
                | Q(developer__isnull=False, assigned_at__isnull=False, work_deadline__isnull=False),
                name='bounty_assigned_has_developer',
            ),
            models.CheckConstraint(
                condition=Q(status=BountyStatus.DRAFT, published_at__isnull=True)
                | Q(
                    status__in=[*FUNDED_STATUSES, BountyStatus.COMPLETED, BountyStatus.EXPIRED],
                    published_at__isnull=False,
                )
                | Q(status=BountyStatus.CANCELLED),
                name='bounty_published_when_funded',
            ),
            models.CheckConstraint(
                condition=~Q(status__in=TERMINAL_STATUSES) | Q(closed_at__isnull=False),
                name='bounty_terminal_closed_at',
            ),
            models.CheckConstraint(
                condition=Q(status__in=TIMED_STATUSES, timeout_at__isnull=False)
                | (~Q(status__in=TIMED_STATUSES) & Q(timeout_at__isnull=True)),
                name='bounty_timeout_when_timed',
            ),
        ]

    def __str__(self):
        return f'Bounty {self.pk}: {self.title}'


class ApplicationStatus(models.TextChoices):
    PENDING = 'pending', 'Pending'
    ACCEPTED = 'accepted', 'Accepted'
    REJECTED = 'rejected', 'Rejected'
    WITHDRAWN = 'withdrawn', 'Withdrawn'


class BountyApplication(CreatedModified):
    bounty = models.ForeignKey(Bounty, on_delete=models.PROTECT, related_name='applications')
    applicant = models.ForeignKey('users.User', on_delete=models.PROTECT, related_name='bounty_applications')
    request_id = models.UUIDField()
    proposal = models.TextField()
    experience = models.TextField(blank=True)
    # Up to three https links, such as a GitHub profile or portfolio. Shown as links, never fetched.
    links = models.JSONField(default=list, blank=True)
    estimated_days = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=16, choices=ApplicationStatus.choices, default=ApplicationStatus.PENDING)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['created_date', 'id']
        indexes = [models.Index(fields=['applicant', 'status'], name='bounty_application_applicant')]
        constraints = [
            models.UniqueConstraint(fields=['applicant', 'request_id'], name='bounty_application_request_once'),
            # One active application per member and bounty
            models.UniqueConstraint(
                fields=['bounty', 'applicant'],
                condition=Q(status__in=[ApplicationStatus.PENDING, ApplicationStatus.ACCEPTED]),
                name='bounty_application_active_once',
            ),
            # Two simultaneous acceptances cannot both succeed
            models.UniqueConstraint(
                fields=['bounty'],
                condition=Q(status=ApplicationStatus.ACCEPTED),
                name='bounty_one_accepted_application',
            ),
            models.CheckConstraint(condition=Q(estimated_days__gte=1), name='bounty_application_estimate_positive'),
        ]

    def __str__(self):
        return f'Application {self.pk} to bounty {self.bounty_id}'


class BountySubmission(CreatedModified):
    """One delivery of the work. Every delivery is kept, including the ones that were sent back for revision."""

    bounty = models.ForeignKey(Bounty, on_delete=models.PROTECT, related_name='submissions')
    developer = models.ForeignKey('users.User', on_delete=models.PROTECT, related_name='bounty_submissions')
    number = models.PositiveSmallIntegerField()
    summary = models.TextField()
    pull_request_url = models.URLField(max_length=URL_MAX_LENGTH)
    deliverable_urls = models.JSONField(default=list, blank=True)
    testing_notes = models.TextField(blank=True)
    instructions = models.TextField(blank=True)
    # What the creator asked to change, when they sent this delivery back
    revision_feedback = models.TextField(blank=True)
    revision_requested_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['number']
        constraints = [
            models.UniqueConstraint(fields=['bounty', 'number'], name='bounty_submission_number_once'),
            models.CheckConstraint(condition=Q(number__gte=1), name='bounty_submission_number_positive'),
        ]

    def __str__(self):
        return f'Submission {self.number} for bounty {self.bounty_id}'


class LedgerEntryType(models.TextChoices):
    FUNDING = 'funding', 'Funding'
    PAYOUT = 'payout', 'Payout'
    REFUND = 'refund', 'Refund'


class BountyLedgerEntry(CreatedModified):
    """A permanent receipt of TNB moving between a wallet and a bounty's escrow."""

    bounty = models.ForeignKey(Bounty, on_delete=models.PROTECT, related_name='ledger_entries')
    wallet = models.ForeignKey('wallets.Wallet', on_delete=models.PROTECT, related_name='+')
    entry_type = models.CharField(max_length=8, choices=LedgerEntryType.choices)
    # Always positive. The type gives the direction: funding debits the wallet, payouts and refunds credit it.
    amount = models.PositiveBigIntegerField()
    # Null when the system made the change, such as refunding an expired bounty
    actor = models.ForeignKey('users.User', on_delete=models.PROTECT, null=True, blank=True, related_name='+')

    class Meta:
        verbose_name_plural = 'Bounty ledger entries'
        ordering = ['created_date', 'id']
        indexes = [
            models.Index(
                fields=['wallet'],
                condition=Q(entry_type=LedgerEntryType.PAYOUT),
                include=['amount'],
                name='bounty_ledger_payouts',
            ),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gte=1, amount__lte=MAX_REWARD), name='bounty_ledger_amount'),
            models.UniqueConstraint(
                fields=['bounty'], condition=Q(entry_type=LedgerEntryType.FUNDING), name='bounty_funded_once'
            ),
            # A reward is paid or refunded, once, and never both
            models.UniqueConstraint(
                fields=['bounty'],
                condition=Q(entry_type__in=[LedgerEntryType.PAYOUT, LedgerEntryType.REFUND]),
                name='bounty_settled_once',
            ),
        ]

    @property
    def balance_delta(self):
        return -self.amount if self.entry_type == LedgerEntryType.FUNDING else self.amount

    def __str__(self):
        return f'{self.get_entry_type_display()} of {self.amount} for bounty {self.bounty_id}'


class EscrowStatus(models.TextChoices):
    HELD = 'held', 'Held'
    RELEASED = 'released', 'Released to developer'
    REFUNDED = 'refunded', 'Refunded to creator'


class BountyEscrow(CreatedModified):
    """The reward a bounty holds. It exists only together with the receipt of the debit that funded it."""

    bounty = models.OneToOneField(Bounty, on_delete=models.PROTECT, related_name='escrow')
    currency = models.ForeignKey('currencies.Currency', on_delete=models.PROTECT, related_name='+')
    amount = models.PositiveBigIntegerField()
    status = models.CharField(max_length=8, choices=EscrowStatus.choices, default=EscrowStatus.HELD)
    funding_entry = models.OneToOneField(BountyLedgerEntry, on_delete=models.PROTECT, related_name='funded_escrow')
    settlement_entry = models.OneToOneField(
        BountyLedgerEntry, on_delete=models.PROTECT, null=True, blank=True, related_name='settled_escrow'
    )

    class Meta:
        verbose_name_plural = 'Bounty escrows'
        constraints = [
            models.CheckConstraint(condition=Q(amount__gte=1, amount__lte=MAX_REWARD), name='bounty_escrow_amount'),
            models.CheckConstraint(
                condition=Q(status=EscrowStatus.HELD, settlement_entry__isnull=True)
                | Q(status__in=[EscrowStatus.RELEASED, EscrowStatus.REFUNDED], settlement_entry__isnull=False),
                name='bounty_escrow_settlement',
            ),
        ]

    @property
    def outstanding_amount(self):
        return self.amount if self.status == EscrowStatus.HELD else 0

    def __str__(self):
        return f'Escrow of {self.amount} for bounty {self.bounty_id} ({self.status})'


class BountyEvent(CreatedModified):
    """The audit trail: every status transition, who made it and why, with its receipt when money moved."""

    bounty = models.ForeignKey(Bounty, on_delete=models.PROTECT, related_name='events')
    # Null for transitions the system makes, such as expiry
    actor = models.ForeignKey('users.User', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    event_type = models.CharField(max_length=24)
    from_status = models.CharField(max_length=20, choices=BountyStatus.choices)
    to_status = models.CharField(max_length=20, choices=BountyStatus.choices)
    # The bounty version this event produced
    version = models.PositiveIntegerField()
    ledger_entry = models.OneToOneField(
        BountyLedgerEntry, on_delete=models.PROTECT, null=True, blank=True, related_name='event'
    )
    # Retrying with the same request ID replays the result. The fingerprint tells a retry from a different request.
    request_id = models.UUIDField(null=True, blank=True)
    request_fingerprint = models.CharField(max_length=64, blank=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['version', 'id']
        constraints = [
            models.UniqueConstraint(fields=['bounty', 'version'], name='bounty_event_version_once'),
            models.UniqueConstraint(
                fields=['actor', 'request_id'], condition=Q(request_id__isnull=False), name='bounty_event_request_once'
            ),
        ]

    def __str__(self):
        return f'{self.event_type} on bounty {self.bounty_id} (v{self.version})'


class DisputeResolution(models.TextChoices):
    RELEASE = 'release', 'Release reward to developer'
    REFUND = 'refund', 'Refund reward to creator'


class BountyDispute(CreatedModified):
    bounty = models.OneToOneField(Bounty, on_delete=models.PROTECT, related_name='dispute')
    # Null when the system escalated the bounty, such as work that waited too long for review
    opened_by = models.ForeignKey('users.User', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    reason = models.TextField()
    previous_status = models.CharField(max_length=20, choices=BountyStatus.choices)
    resolution = models.CharField(max_length=8, choices=DisputeResolution.choices, blank=True)
    resolution_reason = models.TextField(blank=True)
    resolved_by = models.ForeignKey('users.User', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_date']
        permissions = [('resolve_bountydispute', 'Can resolve marketplace disputes and move escrowed TNB')]
        constraints = [
            models.CheckConstraint(
                condition=Q(resolution='', resolution_reason='', resolved_by__isnull=True, resolved_at__isnull=True)
                | (
                    Q(resolution__in=DisputeResolution.values, resolved_by__isnull=False, resolved_at__isnull=False)
                    & ~Q(resolution_reason='')
                ),
                name='bounty_dispute_resolution',
            ),
        ]

    @property
    def is_resolved(self):
        return bool(self.resolution)

    def __str__(self):
        return f'Dispute on bounty {self.bounty_id}'
