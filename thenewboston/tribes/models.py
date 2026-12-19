from typing import ClassVar

from django.db import models
from django.utils import timezone

from .accounting_models import TournamentRevenueTransfer, TribesControl, TribesTransition  # noqa: F401
from .balance import validate_balance_settings
from .wording import TOPICS


class Tournament(models.Model):
    title = models.CharField(max_length=120)
    cover_image = models.ImageField(upload_to='images/tribes/covers/', blank=True)
    # Retain old limits for the historical record only. Open tournaments have no capacity.
    max_players = models.PositiveIntegerField(null=True, blank=True, editable=False)
    status = models.CharField(max_length=16, default='upcoming')
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    state = models.JSONField(default=dict)
    balance_settings = models.JSONField(default=dict, blank=True, validators=[validate_balance_settings])
    currency = models.ForeignKey('currencies.Currency', on_delete=models.PROTECT, null=True)
    total_deposited = models.PositiveBigIntegerField(default=0)
    total_withdrawn = models.PositiveBigIntegerField(default=0)
    system_revenue = models.PositiveBigIntegerField(default=0)
    gameplay_retired_at = models.DateTimeField(null=True, blank=True, editable=False)
    # When what its citizens take into their careers was written down. Null until then, and for a tournament that
    # has not finished.
    career_recorded_at = models.DateTimeField(null=True, blank=True, editable=False)
    # The rules those careers were written under (`career.RULES`). Null until they are written, and for careers
    # written before the rules were numbered. One that is behind is written again.
    career_rules = models.PositiveSmallIntegerField(null=True, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.title

    @property
    def setup_locked(self):
        # The first tick may not have changed the status yet at kickoff.
        return self.status != 'upcoming' or timezone.now() >= self.starts_at

    class Meta:
        constraints: ClassVar[list] = [
            models.CheckConstraint(
                condition=models.Q(status__in=['upcoming', 'active', 'finished']), name='tribes_tournament_status'
            ),
            models.CheckConstraint(
                condition=models.Q(total_withdrawn__lte=models.F('total_deposited')),
                name='tribes_no_unfunded_withdrawal',
            ),
            models.CheckConstraint(
                condition=models.Q(total_deposited__lte=9007199254740991), name='tribes_safe_payments'
            ),
            models.CheckConstraint(condition=models.Q(max_players__gte=1), name='tribes_positive_capacity'),
            models.CheckConstraint(
                condition=models.Q(ends_at__gt=models.F('starts_at')), name='tribes_positive_duration'
            ),
        ]


class ActionReceipt(models.Model):
    tournament = models.ForeignKey(Tournament, on_delete=models.PROTECT)
    actor = models.ForeignKey('users.User', on_delete=models.PROTECT)
    request_id = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    action = models.CharField(max_length=40)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints: ClassVar[list] = [
            models.UniqueConstraint(fields=['tournament', 'actor', 'request_id'], name='tribes_action_once')
        ]


class MoneyEntry(models.Model):
    """Permanent wallet movements; positive amounts enter the tournament reserve."""

    tournament = models.ForeignKey(Tournament, on_delete=models.PROTECT, related_name='money_entries')
    wallet = models.ForeignKey('wallets.Wallet', on_delete=models.PROTECT)
    amount = models.BigIntegerField()
    reason = models.CharField(max_length=80)
    created_at = models.DateTimeField(auto_now_add=True)


class Activity(models.Model):
    tournament = models.ForeignKey(Tournament, on_delete=models.PROTECT, related_name='activity')
    tribe_id = models.PositiveIntegerField()
    user = models.ForeignKey('users.User', on_delete=models.PROTECT, null=True)
    # After a player's name the text starts with a verb; with no player it is a sentence of its own
    text = models.TextField()
    # What the entry is about, so the record can be narrowed without reading its words
    topic = models.CharField(
        max_length=8, choices=[(topic, topic) for topic in TOPICS], default='tribe', db_default='tribe'
    )
    created_at = models.DateTimeField(auto_now_add=True)


class MarketTrade(models.Model):
    """One filled market listing: who bought how much of what from whom, and what it cost. The log is public.

    A side's `account` says whose goods and TNB moved: a player's own (`personal`) or a country's (`tribe`). For a
    country it names the citizen who made or listed the trade when that is known. The opening market sells the world's
    starting supply and is nobody: its side has no user and no country, and its account is `market`.
    """

    ACCOUNTS: ClassVar[list] = [('personal', 'personal'), ('tribe', 'tribe'), ('market', 'market')]

    tournament = models.ForeignKey(Tournament, on_delete=models.CASCADE, related_name='trades')
    # Null for a trade read back from the country records written before this table existed
    listing_id = models.PositiveBigIntegerField(null=True, blank=True)
    item = models.CharField(max_length=40)
    quantity = models.PositiveBigIntegerField()
    # TNB for each one, and for all of them
    price = models.PositiveBigIntegerField()
    total = models.PositiveBigIntegerField()
    buyer = models.ForeignKey('users.User', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    buyer_tribe_id = models.PositiveIntegerField(null=True, blank=True)
    buyer_account = models.CharField(max_length=8, choices=ACCOUNTS)
    seller = models.ForeignKey('users.User', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    seller_tribe_id = models.PositiveIntegerField(null=True, blank=True)
    seller_account = models.CharField(max_length=8, choices=ACCOUNTS)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints: ClassVar[list] = [
            models.CheckConstraint(
                condition=models.Q(total=models.F('price') * models.F('quantity')), name='tribes_trade_total'
            ),
        ]


class TournamentParticipant(models.Model):
    tournament = models.ForeignKey(Tournament, on_delete=models.CASCADE, related_name='participants')
    user = models.ForeignKey('users.User', on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints: ClassVar[list] = [
            models.UniqueConstraint(fields=['tournament', 'user'], name='tribes_participant_once')
        ]


class CareerEntry(models.Model):
    """What one citizen took from one finished tournament into their career. Written once, when it ends.

    The figures are the ones the awards are counted from, and `xp` is what they were worth under the rules of the
    day: see `career`. A career is the sum of a player's entries, so nothing here is ever changed afterwards.
    """

    tournament = models.ForeignKey(Tournament, on_delete=models.CASCADE, related_name='career_entries')
    user = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='tribes_career_entries')
    # The country the player was a citizen of when the tournament ended
    tribe_id = models.PositiveIntegerField()
    country_code = models.CharField(max_length=8)
    country_name = models.CharField(max_length=120)
    is_leader = models.BooleanField(default=False)
    # Where the country ended among `countries` of them. Countries level on war score share a place (`tied`).
    rank = models.PositiveIntegerField(null=True, blank=True)
    tied = models.BooleanField(default=False)
    countries = models.PositiveIntegerField(default=0)
    score = models.BigIntegerField(default=0)
    # The country took first place ahead of at least one other
    won = models.BooleanField(default=False)
    gathered = models.PositiveBigIntegerField(default=0)
    crafted = models.PositiveBigIntegerField(default=0)
    built = models.PositiveBigIntegerField(default=0)
    settled = models.PositiveBigIntegerField(default=0)
    firepower = models.PositiveBigIntegerField(default=0)
    defense = models.PositiveBigIntegerField(default=0)
    traded = models.PositiveBigIntegerField(default=0)
    # The keys of the awards the player won or shares, in the order the awards are shown
    awards = models.JSONField(default=list)
    award_count = models.PositiveSmallIntegerField(default=0)
    xp = models.PositiveBigIntegerField(default=0)
    # What the XP was earned for, by source
    xp_sources = models.JSONField(default=dict)
    # The player's career XP before this tournament was added to it
    xp_before = models.PositiveBigIntegerField(default=0)
    # When the tournament ended, kept here so a career can be read without its tournaments
    ended_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints: ClassVar[list] = [
            models.UniqueConstraint(fields=['tournament', 'user'], name='tribes_career_entry_once')
        ]
        indexes: ClassVar[list] = [
            models.Index(fields=['user', 'ended_at'], name='tribes_career_user_idx'),
            models.Index(fields=['ended_at'], name='tribes_career_ended_idx'),
        ]


class DiplomacyReadReceipt(models.Model):
    """How far a player has read in one conversation: the letters `from_tribe_id` sent to their country `tribe_id`,
    or their country's own chat when both are their country."""

    tournament = models.ForeignKey(Tournament, on_delete=models.CASCADE, related_name='diplomacy_reads')
    user = models.ForeignKey('users.User', on_delete=models.CASCADE)
    tribe_id = models.PositiveIntegerField()
    from_tribe_id = models.PositiveIntegerField()
    message_id = models.PositiveBigIntegerField()

    class Meta:
        constraints: ClassVar[list] = [
            models.UniqueConstraint(
                fields=['tournament', 'user', 'tribe_id', 'from_tribe_id'], name='tribes_diplomacy_read_once'
            )
        ]


class MessageImage(models.Model):
    """A picture sent in a conversation.

    Pictures are uploaded one request at a time before their message is sent, so a picture has no message until the
    message that lists it is accepted. The message itself lives in the tournament state and keeps a copy of what is
    needed to show the picture; this row says who may attach the upload and lets unsent uploads be removed.
    """

    tournament = models.ForeignKey(Tournament, on_delete=models.CASCADE, related_name='message_images')
    owner = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    image = models.ImageField(upload_to='images/tribes/messages/')
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()
    # The ID of the message in the tournament state
    message_id = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes: ClassVar[list] = [
            models.Index(
                fields=['created_at'], condition=models.Q(message_id__isnull=True), name='tribes_unsent_image_idx'
            ),
            models.Index(fields=['tournament', 'message_id'], name='tribes_message_image_idx'),
        ]


class TournamentRestart(models.Model):
    """An immutable receipt and pre-reset archive for an administrator's restart."""

    operation_key = models.UUIDField(unique=True)
    actor = models.ForeignKey('users.User', on_delete=models.PROTECT)
    specification = models.JSONField()
    snapshot = models.JSONField()
    result = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)


class PlotState(models.Model):
    """Only changed terrain quantities and placements; base tiles are generated."""

    tournament = models.ForeignKey(Tournament, on_delete=models.CASCADE, related_name='plot_states')
    plot_id = models.PositiveIntegerField()
    # What is left in the plot's ground of each resource that has been worked, by resource
    supplies = models.JSONField(default=dict)
    buildings = models.JSONField(default=list)
    updated_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['tournament', 'plot_id'], name='tribes_plot_once')]
