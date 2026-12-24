"""Alliance economy and isolated war battle state."""

import uuid

from django.db import models
from django.db.models import Q
from django.utils import timezone


class AllianceLock(models.Model):
    """One short-lived transaction lock orders all shared-bank mutations."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)


class Alliance(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=40)
    name_key = models.CharField(max_length=80, unique=True)
    description = models.CharField(max_length=300, blank=True)
    state = models.CharField(max_length=12, default='peaceful')
    bank_coins = models.PositiveBigIntegerField(default=0)
    materials = models.JSONField(default=dict)
    items = models.JSONField(default=dict)
    peace_requested_at = models.DateTimeField(null=True, blank=True)
    peace_at = models.DateTimeField(null=True, blank=True)
    cooldown_until = models.DateTimeField(null=True, blank=True)
    active_war = models.ForeignKey(
        'AllianceWar', null=True, blank=True, on_delete=models.PROTECT, related_name='locked_alliances'
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(state__in=['peaceful', 'ready', 'war']), name='hf_alliance_valid_state'),
            models.CheckConstraint(
                condition=Q(bank_coins__lte=9_007_199_254_740_991), name='hf_alliance_bank_coin_limit'
            ),
        ]


class AllianceMembership(models.Model):
    player = models.OneToOneField('Player', on_delete=models.PROTECT, related_name='alliance_membership')
    alliance = models.ForeignKey(Alliance, on_delete=models.PROTECT, related_name='memberships')
    # Legacy storage retained for rolling deploys; new battles use Player.deck.
    war_deck = models.JSONField(default=list)
    joined_at = models.DateTimeField(default=timezone.now)


class AllianceEmblem(models.Model):
    """Normalized public artwork kept in the database across web deployments."""

    alliance = models.OneToOneField(Alliance, on_delete=models.CASCADE, related_name='emblem')
    version = models.UUIDField(default=uuid.uuid4, editable=False)
    content = models.BinaryField(editable=False)
    width = models.PositiveSmallIntegerField()
    height = models.PositiveSmallIntegerField()
    updated_at = models.DateTimeField(auto_now=True)


class AllianceJoinRequest(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    alliance = models.ForeignKey(Alliance, on_delete=models.PROTECT, related_name='join_requests')
    player = models.ForeignKey('Player', on_delete=models.PROTECT, related_name='alliance_requests')
    kind = models.CharField(max_length=12, default='request')
    status = models.CharField(max_length=12, default='pending')
    invited_by = models.ForeignKey(
        'Player', null=True, on_delete=models.PROTECT, related_name='alliance_invitations_sent'
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['alliance', 'player'], condition=Q(status='pending'), name='hf_one_pending_alliance_request'
            )
        ]


class AllianceEvent(models.Model):
    alliance = models.ForeignKey(Alliance, on_delete=models.PROTECT, related_name='events')
    actor = models.ForeignKey('Player', null=True, blank=True, on_delete=models.PROTECT)
    kind = models.CharField(max_length=40)
    message = models.CharField(max_length=500)
    data = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-created_at', '-id']


class CraftInventory(models.Model):
    player = models.OneToOneField('Player', primary_key=True, on_delete=models.PROTECT, related_name='craft_inventory')
    materials = models.JSONField(default=dict)


class CraftProject(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    alliance = models.ForeignKey(Alliance, null=True, blank=True, on_delete=models.PROTECT, related_name='projects')
    player = models.ForeignKey('Player', null=True, blank=True, on_delete=models.PROTECT, related_name='craft_projects')
    created_by = models.ForeignKey('Player', on_delete=models.PROTECT, related_name='started_craft_projects')
    recipe_id = models.CharField(max_length=64)
    output_definition_id = models.CharField(max_length=64)
    ingredients = models.JSONField(default=dict)
    required_balance = models.PositiveBigIntegerField(default=0)
    duration_seconds = models.PositiveIntegerField()
    progress_seconds = models.FloatField(default=0)
    status = models.CharField(max_length=12, default='active')
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(alliance__isnull=False, player__isnull=True) | Q(alliance__isnull=True, player__isnull=False)
                ),
                name='hf_craft_project_one_owner',
            ),
            models.CheckConstraint(condition=Q(progress_seconds__gte=0), name='hf_craft_nonnegative_progress'),
        ]


class AllianceTrade(models.Model):
    """Legacy records only; bank trading has no runtime API or game logic.

    Keep this table mapped while the previous web revision may still serve
    during deployment or rollback. A later deployment can remove the table
    once no supported revision needs it.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    sender = models.ForeignKey(Alliance, on_delete=models.PROTECT, related_name='outgoing_trades')
    recipient = models.ForeignKey(Alliance, on_delete=models.PROTECT, related_name='incoming_trades')
    offered = models.JSONField(default=dict)
    requested = models.JSONField(default=dict)
    created_by = models.ForeignKey('Player', on_delete=models.PROTECT)
    status = models.CharField(max_length=12, default='pending')
    created_at = models.DateTimeField(default=timezone.now)
    closed_at = models.DateTimeField(null=True, blank=True)


class AllianceWar(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    attacker = models.ForeignKey(Alliance, on_delete=models.PROTECT, related_name='declared_wars')
    defender = models.ForeignKey(Alliance, on_delete=models.PROTECT, related_name='received_wars')
    declared_by = models.ForeignKey('Player', on_delete=models.PROTECT)
    status = models.CharField(max_length=12, default='active')
    winner = models.ForeignKey(Alliance, null=True, blank=True, on_delete=models.PROTECT, related_name='won_wars')
    finish_reason = models.CharField(max_length=32, blank=True)
    loot = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)
    last_elimination_at = models.DateTimeField(default=timezone.now)
    deadline = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~Q(attacker=models.F('defender')), name='hf_war_distinct_alliances')
        ]


class WarParticipant(models.Model):
    war = models.ForeignKey(AllianceWar, on_delete=models.PROTECT, related_name='participants')
    alliance = models.ForeignKey(Alliance, on_delete=models.PROTECT, related_name='war_participants')
    player = models.ForeignKey('Player', on_delete=models.PROTECT, related_name='war_participations')
    # Legacy war-long snapshot; active WarBattle.state remains authoritative.
    deck = models.JSONField(default=list)
    eliminated_at = models.DateTimeField(null=True, blank=True)
    elimination_reason = models.CharField(max_length=32, blank=True)
    active_battle = models.ForeignKey(
        'WarBattle', null=True, blank=True, on_delete=models.PROTECT, related_name='occupied_participants'
    )
    cooldown_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['war', 'player'], name='hf_one_participation_per_war')]


class WarBattle(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    war = models.ForeignKey(AllianceWar, on_delete=models.PROTECT, related_name='battles')
    attacker = models.ForeignKey(WarParticipant, on_delete=models.PROTECT, related_name='attacks')
    defender = models.ForeignKey(WarParticipant, on_delete=models.PROTECT, related_name='defenses')
    state = models.JSONField(default=dict)
    plans = models.JSONField(default=dict)
    drafts = models.JSONField(default=dict)
    status = models.CharField(max_length=12, default='active')
    deadline = models.DateTimeField()
    created_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)


class AllianceMutation(models.Model):
    """A player's idempotency key for economic mutations and crafting starts."""

    player = models.ForeignKey('Player', on_delete=models.PROTECT)
    request_id = models.UUIDField()
    fingerprint = models.TextField()
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['player', 'request_id'], name='hf_alliance_unique_mutation')]
