import secrets
import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce, NullIf


def new_account_number():
    """Opaque public game wallet identifier, with no associated signing key."""
    return secrets.token_hex(32)


class Account(models.Model):
    account_number = models.CharField(primary_key=True, max_length=64, default=new_account_number, editable=False)
    balance = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(balance__lte=9_007_199_254_740_991), name='hf_account_coin_limit'),
        ]

    def __str__(self):
        return self.account_number


class GameTransfer(models.Model):
    """Atomic, idempotent transfers of Hearthfront game coins between players."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    sender = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='sent_transfers')
    recipient = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='received_transfers')
    amount = models.PositiveBigIntegerField()
    transaction_fee = models.PositiveBigIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name='hf_transfer_positive'),
            models.CheckConstraint(condition=Q(amount__lte=9_007_199_254_740_991), name='hf_transfer_coin_limit'),
            models.CheckConstraint(condition=~Q(sender=models.F('recipient')), name='hf_transfer_distinct_accounts'),
        ]
        ordering = ['-created_at', '-id']


class Player(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='hearthfront_player')
    account = models.OneToOneField(Account, on_delete=models.PROTECT, related_name='player')
    deck = models.JSONField(default=list)
    deck_refill = models.JSONField(default=dict, db_default={})
    fort_name = models.CharField(max_length=40, default='The last light keep')
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.user.username


class PlayerImage(models.Model):
    """Small normalized public images persisted with the application database."""

    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name='images')
    kind = models.CharField(max_length=6, choices=[('avatar', 'Avatar'), ('fort', 'Fort')])
    version = models.UUIDField(default=uuid.uuid4, editable=False)
    content = models.BinaryField(editable=False)
    width = models.PositiveSmallIntegerField()
    height = models.PositiveSmallIntegerField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['player', 'kind'], name='hf_one_image_per_player_kind'),
            models.CheckConstraint(condition=Q(kind__in=['avatar', 'fort']), name='hf_valid_player_image_kind'),
        ]


class PlayerCrest(models.Model):
    player = models.ForeignKey(Player, on_delete=models.PROTECT, related_name='crests')
    edition_id = models.CharField(max_length=32)
    source = models.CharField(max_length=16, default='chapter')
    earned_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['player', 'edition_id'], name='hf_one_crest_per_player_edition'),
        ]


class ChapterProgress(models.Model):
    player = models.ForeignKey(Player, on_delete=models.PROTECT, related_name='chapter_progress')
    edition_id = models.CharField(max_length=32)
    completed_stages = models.PositiveSmallIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['player', 'edition_id'], name='hf_one_progress_per_player_edition'),
            models.CheckConstraint(condition=Q(completed_stages__lte=5), name='hf_chapter_progress_at_most_five'),
        ]


class Card(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(Player, on_delete=models.PROTECT, related_name='cards')
    definition_id = models.CharField(max_length=64)
    starter = models.BooleanField(default=False)
    health = models.PositiveSmallIntegerField(default=1)
    xp = models.PositiveIntegerField(default=0)
    matches = models.PositiveIntegerField(default=0)
    wins = models.PositiveIntegerField(default=0)
    destroyed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['owner', 'destroyed_at'])]

    def __str__(self):
        return f'{self.definition_id} ({self.id})'


class Listing(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    card = models.ForeignKey(Card, on_delete=models.PROTECT, related_name='listings')
    seller = models.ForeignKey(Player, on_delete=models.PROTECT, related_name='listings')
    buyer = models.ForeignKey(Player, null=True, blank=True, on_delete=models.PROTECT, related_name='purchases')
    price = models.PositiveBigIntegerField()
    status = models.CharField(
        max_length=12, default='active', choices=[('active', 'Active'), ('sold', 'Sold'), ('cancelled', 'Cancelled')]
    )
    created_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['card'], condition=Q(status='active'), name='hf_one_active_listing_per_card'
            ),
            models.CheckConstraint(check=Q(price__gt=0), name='hf_listing_price_positive'),
        ]


class Match(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    player = models.ForeignKey(Player, on_delete=models.PROTECT, related_name='matches')
    state = models.JSONField()
    # Rankings should not decompress every saved battle log just to read its result.
    winner = models.GeneratedField(
        expression=Coalesce(
            NullIf(KeyTextTransform('winner', 'state'), models.Value('null'), output_field=models.TextField()),
            models.Value(''),
            output_field=models.TextField(),
        ),
        output_field=models.TextField(),
        db_persist=True,
    )
    ai_plan = models.JSONField(default=dict)
    draft_plan = models.JSONField(default=dict)
    card_ids = models.JSONField(default=list)
    chapter_id = models.CharField(max_length=32, blank=True, default='')
    stage_number = models.PositiveSmallIntegerField(null=True, blank=True)
    status = models.CharField(max_length=12, default='active', choices=[('active', 'Active'), ('finished', 'Finished')])
    deadline = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(
                fields=['-finished_at', '-id'], name='hf_finished_match_recent', condition=Q(status='finished')
            ),
            models.Index(fields=['deadline'], name='hf_active_match_deadline', condition=Q(status='active')),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['player'], condition=Q(status='active'), name='hf_one_active_match_per_player'
            ),
            models.CheckConstraint(
                condition=(
                    Q(chapter_id='', stage_number__isnull=True)
                    | (~Q(chapter_id='') & Q(stage_number__isnull=False, stage_number__gte=1, stage_number__lte=5))
                ),
                name='hf_match_chapter_requires_stage',
            ),
        ]


class WalletEvent(models.Model):
    player = models.ForeignKey(Player, on_delete=models.PROTECT, related_name='wallet_events')
    amount = models.BigIntegerField()
    kind = models.CharField(max_length=24)
    description = models.CharField(max_length=300)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    reference = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']


# Registered here so Django discovers the separate alliance domain models.
from .alliance_models import (  # noqa: E402,F401
    Alliance,
    AllianceEmblem,
    AllianceEvent,
    AllianceJoinRequest,
    AllianceLock,
    AllianceMembership,
    AllianceMutation,
    AllianceTrade,
    AllianceWar,
    CraftInventory,
    CraftProject,
    WarBattle,
    WarParticipant,
)
