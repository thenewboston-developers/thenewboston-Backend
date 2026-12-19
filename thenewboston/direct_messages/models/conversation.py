from django.db import models

from thenewboston.general.models import CreatedModified


class Conversation(CreatedModified):
    """
    Each pair of members has one conversation, which begins with the first message. The member with the smaller id
    is `user_one`, so the pair is stored one way only. For saved messages both ids are the owner's, and only the
    first read state is used.

    What each of the two has read is kept here as well, in a pair of columns per member: every list and count of the
    inbox then reads this table alone.
    """

    user_one = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    user_two = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    # Who wrote first. Counted to limit how many members one account can approach in a day.
    initiator = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    # Null once every message is deleted. Such a conversation is in nobody's inbox.
    last_message = models.ForeignKey(
        'direct_messages.DirectMessage', on_delete=models.SET_NULL, related_name='+', blank=True, null=True
    )
    last_message_date = models.DateTimeField(blank=True, null=True)
    user_one_last_read_message_id = models.PositiveBigIntegerField(default=0)
    user_one_unread_count = models.PositiveIntegerField(default=0)
    user_two_last_read_message_id = models.PositiveBigIntegerField(default=0)
    user_two_unread_count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(user_one__lte=models.F('user_two')), name='conversation_members_in_order'
            ),
            models.UniqueConstraint(fields=['user_one', 'user_two'], name='unique_conversation_members'),
        ]
        indexes = [
            models.Index(fields=['user_one', '-last_message_date'], name='conversation_inbox_one_idx'),
            models.Index(fields=['user_two', '-last_message_date'], name='conversation_inbox_two_idx'),
            models.Index(fields=['initiator', 'created_date'], name='conversation_initiator_idx'),
        ]

    def __str__(self):
        return f'Conversation {self.pk} (users {self.user_one_id} and {self.user_two_id})'

    def _slot(self, user_id):
        if user_id == self.user_one_id:
            return 'user_one'
        if user_id == self.user_two_id:
            return 'user_two'
        raise ValueError(f'User {user_id} is not a member of conversation {self.pk}')

    def get_last_read_message_id(self, user_id):
        return getattr(self, f'{self._slot(user_id)}_last_read_message_id')

    def get_other_user(self, user_id):
        return self.user_two if self._slot(user_id) == 'user_one' else self.user_one

    def get_other_user_id(self, user_id):
        return self.user_two_id if self._slot(user_id) == 'user_one' else self.user_one_id

    def get_unread_count(self, user_id):
        return getattr(self, f'{self._slot(user_id)}_unread_count')

    def set_read_state(self, user_id, *, last_read_message_id=None, unread_count=None):
        """Changes what a member has read and returns the names of the fields to save."""
        slot = self._slot(user_id)
        changed = []

        for name, value in (('last_read_message_id', last_read_message_id), ('unread_count', unread_count)):
            if value is not None:
                setattr(self, f'{slot}_{name}', value)
                changed.append(f'{slot}_{name}')

        return changed
