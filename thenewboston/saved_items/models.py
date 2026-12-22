from django.db import models

from thenewboston.general.models import CreatedModified

TARGETS = ('post', 'comment', 'direct_message', 'room_message', 'room_comment')


def one_target():
    condition = models.Q()
    for target in TARGETS:
        condition |= models.Q(**{f'{field}__isnull': field != target for field in TARGETS})
    return condition


class SavedItem(CreatedModified):
    """A private reference to a message. Its content and access rules always come from the original."""

    owner = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    post = models.ForeignKey('social.Post', on_delete=models.CASCADE, null=True, related_name='+')
    comment = models.ForeignKey('social.Comment', on_delete=models.CASCADE, null=True, related_name='+')
    direct_message = models.ForeignKey(
        'direct_messages.DirectMessage', on_delete=models.CASCADE, null=True, related_name='+'
    )
    room_message = models.ForeignKey('chat_rooms.RoomMessage', on_delete=models.CASCADE, null=True, related_name='+')
    room_comment = models.ForeignKey(
        'chat_rooms.RoomMessageComment', on_delete=models.CASCADE, null=True, related_name='+'
    )

    class Meta:
        constraints = [
            models.CheckConstraint(condition=one_target(), name='saved_item_one_target'),
            *[
                models.UniqueConstraint(
                    fields=['owner', target],
                    condition=models.Q(**{f'{target}__isnull': False}),
                    name=f'unique_saved_{target}',
                )
                for target in TARGETS
            ],
        ]
        indexes = [models.Index(fields=['owner', '-id'], name='saved_item_owner_page_idx')]

    @property
    def kind(self):
        return next(target for target in TARGETS if getattr(self, f'{target}_id') is not None)
