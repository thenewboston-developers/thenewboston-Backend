import uuid

from django.db import models

from thenewboston.general.models import CreatedModified

from .rules import initial_position


class ChessMatch(CreatedModified):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        ACTIVE = 'active', 'Active'
        FINISHED = 'finished', 'Finished'
        CANCELLED = 'cancelled', 'Cancelled'
        DECLINED = 'declined', 'Declined'
        EXPIRED = 'expired', 'Expired'

    SIDE_CHOICES = [('black', 'Black'), ('white', 'White')]

    # The creator: a member, or nobody when a signed-out visitor plays through a guest session.
    host = models.ForeignKey(
        'users.User', on_delete=models.PROTECT, related_name='chess_as_host', null=True, blank=True
    )
    guest = models.ForeignKey(
        'users.User', on_delete=models.PROTECT, related_name='chess_as_guest', null=True, blank=True
    )
    guest_session = models.ForeignKey('general.GuestGameSession', on_delete=models.CASCADE, null=True, blank=True)
    request_id = models.UUIDField(default=uuid.uuid4)
    mode = models.CharField(max_length=8, choices=[('computer', 'Computer'), ('human', 'Human')])
    difficulty = models.CharField(max_length=6, default='normal')
    computer_reward = models.JSONField(null=True, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    currency = models.ForeignKey('currencies.Currency', on_delete=models.PROTECT, null=True, blank=True)
    stake_amount = models.PositiveBigIntegerField(default=0)
    prize_pool_total = models.PositiveBigIntegerField(default=0)
    settled = models.BooleanField(default=False)
    # The host's color. The guest, or the computer, plays the other one. White moves first.
    host_side = models.CharField(max_length=5, choices=SIDE_CHOICES)
    position = models.JSONField(default=initial_position)
    # Display notation is separate from the engine's repetition tracking.
    history = models.JSONField(default=list, blank=True)
    # The same moves in coordinate notation, so a client can replay the game without a rules engine.
    moves = models.JSONField(default=list, blank=True)
    active_side = models.CharField(max_length=5, choices=SIDE_CHOICES, null=True, blank=True)
    last_move = models.JSONField(null=True, blank=True)
    move_count = models.PositiveSmallIntegerField(default=0)
    time_limit_seconds = models.PositiveIntegerField(default=900)
    clock_black_ms = models.PositiveIntegerField(default=900000)
    clock_white_ms = models.PositiveIntegerField(default=900000)
    turn_started_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    winner = models.CharField(max_length=5, choices=SIDE_CHOICES, null=True, blank=True)
    result_reason = models.CharField(max_length=24, blank=True)
    version = models.PositiveIntegerField(default=1)
    rematch_of = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        ordering = ['-created_date']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(host__isnull=False, guest_session__isnull=True)
                | models.Q(host__isnull=True, guest_session__isnull=False, mode='computer', stake_amount=0),
                name='chess_owner',
            ),
            models.UniqueConstraint(fields=['guest_session', 'request_id'], name='chess_guest_request_once'),
            models.UniqueConstraint(fields=['host', 'request_id'], name='chess_create_request_once'),
            models.CheckConstraint(condition=~models.Q(host=models.F('guest')), name='chess_distinct_players'),
            models.CheckConstraint(
                condition=models.Q(mode='human', guest__isnull=False)
                | models.Q(mode='computer', guest__isnull=True, stake_amount=0),
                name='chess_mode_players',
            ),
            models.CheckConstraint(condition=models.Q(stake_amount__lte=1000000000), name='chess_stake_cap'),
            models.CheckConstraint(
                condition=models.Q(time_limit_seconds__in=[300, 600, 900, 1800]), name='chess_clock'
            ),
            models.CheckConstraint(condition=models.Q(host_side__in=['black', 'white']), name='chess_host_side'),
        ]


class ChessLedgerEntry(CreatedModified):
    match = models.ForeignKey(ChessMatch, on_delete=models.PROTECT, related_name='ledger_entries')
    wallet = models.ForeignKey('wallets.Wallet', on_delete=models.PROTECT)
    action = models.CharField(max_length=12, choices=[('stake', 'Stake'), ('refund', 'Refund'), ('payout', 'Payout')])
    amount = models.BigIntegerField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['match', 'wallet', 'action'], name='chess_ledger_once')]


class ChessEvent(CreatedModified):
    match = models.ForeignKey(ChessMatch, on_delete=models.CASCADE, related_name='events')
    version = models.PositiveIntegerField()
    event_type = models.CharField(max_length=24)
    payload = models.JSONField(default=dict)

    class Meta:
        ordering = ['version']
        constraints = [models.UniqueConstraint(fields=['match', 'version'], name='chess_event_version')]


INITIAL_RATING = 1200


class RatingPool(models.TextChoices):
    BLITZ = 'blitz', 'Blitz'
    RAPID = 'rapid', 'Rapid'
    CLASSICAL = 'classical', 'Classical'
    PUZZLES = 'puzzles', 'Puzzles'


class ChessRating(CreatedModified):
    user = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='chess_ratings')
    pool = models.CharField(max_length=12, choices=RatingPool.choices)
    rating = models.PositiveIntegerField(default=INITIAL_RATING)
    peak = models.PositiveIntegerField(default=INITIAL_RATING)
    games = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'pool'], name='chess_rating_per_pool')]


class ChessRatingEvent(CreatedModified):
    """Append-only record of the first rated result for a player in a match or puzzle."""

    user = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='chess_rating_events')
    pool = models.CharField(max_length=12, choices=RatingPool.choices)
    match = models.ForeignKey(ChessMatch, on_delete=models.PROTECT, related_name='rating_events', null=True)
    puzzle_id = models.CharField(max_length=64, null=True)
    result = models.CharField(max_length=4, choices=[('win', 'Win'), ('draw', 'Draw'), ('loss', 'Loss')])
    opponent_rating = models.PositiveIntegerField()
    before = models.PositiveIntegerField()
    after = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'match'], name='chess_rate_match_once'),
            models.UniqueConstraint(fields=['user', 'puzzle_id'], name='chess_rate_puzzle_once'),
            models.CheckConstraint(
                condition=models.Q(pool=RatingPool.PUZZLES, match__isnull=True, puzzle_id__isnull=False)
                | models.Q(
                    pool__in=[RatingPool.BLITZ, RatingPool.RAPID, RatingPool.CLASSICAL],
                    match__isnull=False,
                    puzzle_id__isnull=True,
                ),
                name='chess_rating_source',
            ),
        ]
        indexes = [models.Index(fields=['user', 'pool', '-id'], name='chess_rating_history')]

    @property
    def delta(self):
        return self.after - self.before


class ChessPuzzleAttempt(CreatedModified):
    """The player's current board. Completed ratings live independently in ChessRatingEvent."""

    user = models.OneToOneField('users.User', on_delete=models.CASCADE, related_name='chess_puzzle_attempt', null=True)
    guest_session = models.OneToOneField('general.GuestGameSession', on_delete=models.CASCADE, null=True)
    puzzle_id = models.CharField(max_length=64)
    ply = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(
        max_length=8, choices=[('active', 'Active'), ('missed', 'Missed'), ('solved', 'Solved')], default='active'
    )
    rated = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(user__isnull=False, guest_session__isnull=True)
                | models.Q(user__isnull=True, guest_session__isnull=False, rated=False),
                name='chess_puzzle_owner',
            ),
        ]
