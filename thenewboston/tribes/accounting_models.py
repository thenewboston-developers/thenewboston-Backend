"""Permanent Tribes accounting and cutover receipts, never gameplay reset targets."""

from django.db import models


class TribesControl(models.Model):
    """Fail-closed operational gate; independent from the shared Celery queues."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    writes_enabled = models.BooleanField(default=False)
    processing_enabled = models.BooleanField(default=False)
    transition_completed = models.BooleanField(default=False)
    modified_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name='tribes_control_singleton')]


class TournamentRevenueTransfer(models.Model):
    """A source-labelled fund deposit, including the original financial evidence."""

    tournament = models.OneToOneField('tribes.Tournament', on_delete=models.PROTECT, related_name='revenue_transfer')
    fund = models.ForeignKey('game_rewards.GameFund', on_delete=models.PROTECT, related_name='tournament_transfers')
    amount = models.PositiveBigIntegerField()
    source_total_deposited = models.PositiveBigIntegerField()
    source_total_withdrawn = models.PositiveBigIntegerField()
    source_system_revenue = models.PositiveBigIntegerField()
    source_money_entries = models.JSONField()
    source_sha256 = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount=models.F('source_system_revenue')), name='tribes_revenue_total'
            ),
            models.CheckConstraint(
                condition=models.Q(source_total_deposited=models.F('source_total_withdrawn') + models.F('amount')),
                name='tribes_revenue_settled',
            ),
        ]


class TribesTransition(models.Model):
    """Idempotency and audit record for an explicit, Tribes-only gameplay reset."""

    operation_key = models.UUIDField(unique=True)
    specification = models.JSONField()
    snapshot = models.JSONField()
    result = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)
