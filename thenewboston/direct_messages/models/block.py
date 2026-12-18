from django.db import models

from thenewboston.general.models import CreatedModified


class DirectMessageBlock(CreatedModified):
    """One member refusing the messages of another. While it stands, neither of the two can write to the other."""

    blocker = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='direct_message_blocks')
    blocked = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['blocker', 'blocked'], name='unique_direct_message_block')]

    def __str__(self):
        return f'Direct message block {self.pk} (user {self.blocker_id} blocks user {self.blocked_id})'
