import uuid

from django.db import models
from django.utils import timezone

from thenewboston.general.models import CreatedModified


class GameInvite(CreatedModified):
    """An offer to start a free game. No match or clock exists until a second member accepts."""

    token = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    host = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    game = models.CharField(max_length=24)
    expires_at = models.DateTimeField(db_index=True)
    cancelled = models.BooleanField(default=False)
    accepted_by = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+', null=True)
    # Paired with game, just like the Games hub's open matches.
    match_id = models.PositiveBigIntegerField(null=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(accepted_by__isnull=True, match_id__isnull=True)
                | (
                    models.Q(accepted_by__isnull=False, match_id__isnull=False, cancelled=False)
                    & ~models.Q(host=models.F('accepted_by'))
                ),
                name='game_invite_valid_acceptance',
            ),
        ]

    @property
    def status(self):
        if self.match_id is not None:
            return 'accepted'
        if self.cancelled:
            return 'cancelled'
        if self.expires_at <= timezone.now():
            return 'expired'
        return 'pending'
