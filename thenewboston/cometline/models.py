from django.db import models

from thenewboston.general.models import CreatedModified

from .catalog import COMETS, FIRST_COMET

COMET_CHOICES = [(comet, details['name']) for comet, details in COMETS.items()]


class DailySky(CreatedModified):
    """The one sky everybody flies on a day (UTC). Its seed stays unknown until somebody opens it."""

    date = models.DateField(unique=True)
    name = models.CharField(max_length=64)
    seed = models.PositiveBigIntegerField()

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(seed__gt=0, seed__lt=2**32), name='cometline_sky_seed_range'),
        ]

    def __str__(self):
        return f'{self.date} {self.name}'


class Flight(CreatedModified):
    """A finished flight. The score and coins come from replaying its taps, never from the browser."""

    sky = models.ForeignKey(DailySky, on_delete=models.PROTECT, related_name='flights')
    user = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    request_id = models.UUIDField()
    # The ticks between taps, and the first few of them on their own, which tell a copied flight from a new one
    taps = models.JSONField()
    opening = models.CharField(blank=True, max_length=80)
    comet = models.CharField(choices=COMET_CHOICES, default=FIRST_COMET, max_length=16)
    score = models.PositiveIntegerField()
    stars = models.PositiveIntegerField()
    coins = models.PositiveIntegerField()
    # The part of the coins that was paid in TNB
    coins_paid = models.PositiveIntegerField(default=0)
    best_chain = models.PositiveIntegerField()
    ticks = models.PositiveIntegerField()
    # Where the flight ended, for the marker other players see
    end_x = models.FloatField()
    end_y = models.FloatField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'request_id'], name='cometline_flight_once'),
            models.CheckConstraint(
                condition=models.Q(coins_paid__lte=models.F('coins')), name='cometline_flight_coins_paid'
            ),
        ]
        indexes = [
            models.Index(
                condition=~models.Q(opening=''), fields=['sky', 'opening'], name='cometline_flight_opening_idx'
            ),
        ]


class SkyResult(CreatedModified):
    """A member's day: their best flight in that sky, which the leaderboard ranks, and the coins they were paid."""

    sky = models.ForeignKey(DailySky, on_delete=models.PROTECT, related_name='results')
    user = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    best = models.ForeignKey(Flight, on_delete=models.CASCADE, null=True, related_name='+')
    # Copies of the best flight's score and the moment it was set, so the leaderboard needs one index
    best_score = models.PositiveIntegerField(default=0)
    best_at = models.DateTimeField(null=True)
    flights = models.PositiveIntegerField(default=0)
    ticks = models.PositiveBigIntegerField(default=0)
    coins_paid = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['sky', 'user'], name='cometline_result_once')]
        indexes = [
            models.Index(fields=['sky', '-best_score', 'best_at'], name='cometline_day_board_idx'),
            models.Index(fields=['user', '-best_score'], name='cometline_user_best_idx'),
        ]


class Pilot(CreatedModified):
    """The comet a member flies."""

    user = models.OneToOneField('users.User', on_delete=models.CASCADE, primary_key=True, related_name='+')
    comet = models.CharField(choices=COMET_CHOICES, default=FIRST_COMET, max_length=16)


class CometPurchase(CreatedModified):
    """A comet a member bought. The deposit is the receipt for the TNB it added to the game reward fund."""

    user = models.ForeignKey('users.User', on_delete=models.PROTECT, related_name='+')
    comet = models.CharField(choices=COMET_CHOICES, max_length=16)
    price = models.PositiveIntegerField()
    deposit = models.OneToOneField('game_rewards.GameFundDeposit', on_delete=models.PROTECT, related_name='+')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'comet'], name='cometline_comet_once')]
