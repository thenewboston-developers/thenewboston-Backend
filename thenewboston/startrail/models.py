from django.db import models

from thenewboston.general.models import CreatedModified


class StartrailResult(CreatedModified):
    """A member's best validated daily route, with no monetary rewards."""

    user = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    date = models.DateField()
    rules_version = models.PositiveSmallIntegerField(default=1)
    stars = models.PositiveSmallIntegerField()
    moves = models.PositiveSmallIntegerField()
    path = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'date', 'rules_version'], name='startrail_one_daily_best'),
            models.CheckConstraint(condition=models.Q(stars__lte=8), name='startrail_stars_in_range'),
            models.CheckConstraint(condition=models.Q(moves__gte=1, moves__lte=18), name='startrail_moves_in_range'),
        ]
        indexes = [models.Index(fields=['date', 'rules_version', '-stars', 'moves'], name='startrail_daily_ranking')]
