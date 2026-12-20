from django.db import models

from thenewboston.general.models import CreatedModified


class PostReaction(CreatedModified):
    """One emoji that one user answered a post with. A user can react to a post with several emojis, each one once."""

    post = models.ForeignKey('social.Post', on_delete=models.CASCADE, related_name='reactions')
    user = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='post_reactions')
    emoji = models.CharField(max_length=32)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('post', 'user', 'emoji'), name='unique_post_reaction'),
        ]
        # The order in which a post shows its reactions: the emoji that was used first stays first
        ordering = ('created_date', 'id')

    def __str__(self):
        return f'{self.user_id} reacted {self.emoji} to post {self.post_id}'
