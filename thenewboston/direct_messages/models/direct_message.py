from django.db import models

from thenewboston.general.models import CreatedModified


class DirectMessage(CreatedModified):
    conversation = models.ForeignKey('direct_messages.Conversation', on_delete=models.CASCADE, related_name='messages')
    sender = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    content = models.TextField()
    # Chosen by the page that sends the message. A request that is repeated, because its answer got lost, then finds
    # the message it made the first time instead of sending it twice.
    client_id = models.UUIDField(blank=True, null=True)
    # When the text was last changed by its sender. `modified_date` cannot tell, it moves with any save.
    edited_date = models.DateTimeField(blank=True, null=True)

    class Meta:
        constraints = [
            # Messages without a client id do not collide: PostgreSQL holds nulls to be distinct
            models.UniqueConstraint(fields=['sender', 'client_id'], name='unique_direct_message_client_id'),
        ]
        indexes = [models.Index(fields=['conversation', 'id'], name='direct_message_page_idx')]

    def __str__(self):
        # Without the text: this is what the admin and the logs show of a private message
        return f'Direct message {self.pk} (conversation {self.conversation_id}, sender {self.sender_id})'
