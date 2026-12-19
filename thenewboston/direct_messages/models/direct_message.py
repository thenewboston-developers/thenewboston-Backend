from django.db import models

from thenewboston.general.models import CreatedModified


class DirectMessage(CreatedModified):
    conversation = models.ForeignKey('direct_messages.Conversation', on_delete=models.CASCADE, related_name='messages')
    sender = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    content = models.TextField()
    price_amount = models.PositiveBigIntegerField(blank=True, null=True)
    price_currency = models.ForeignKey('currencies.Currency', blank=True, null=True, on_delete=models.SET_NULL)
    # Chosen by the page that sends the message. A request that is repeated, because its answer got lost, then finds
    # the message it made the first time instead of sending it twice.
    client_id = models.UUIDField(blank=True, null=True)
    # When the text was last changed by its sender. `modified_date` cannot tell, it moves with any save.
    edited_date = models.DateTimeField(blank=True, null=True)

    class Meta:
        constraints = [
            # A currency can be deleted later. Keep the amount and retry key on its receipt.
            models.CheckConstraint(
                condition=models.Q(price_amount__isnull=True, price_currency__isnull=True)
                | models.Q(price_amount__isnull=False, price_amount__gt=0, client_id__isnull=False),
                name='direct_message_valid_transfer',
            ),
            # Messages without a client id do not collide: PostgreSQL holds nulls to be distinct
            models.UniqueConstraint(fields=['sender', 'client_id'], name='unique_direct_message_client_id'),
        ]
        indexes = [models.Index(fields=['conversation', 'id'], name='direct_message_page_idx')]

    def __str__(self):
        # Without the text: this is what the admin and the logs show of a private message
        return f'Direct message {self.pk} (conversation {self.conversation_id}, sender {self.sender_id})'
