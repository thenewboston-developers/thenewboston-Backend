from django.db import models
from django.db.models.functions import Lower

from thenewboston.general.models import CreatedModified


class Room(CreatedModified):
    class Kind(models.TextChoices):
        CHANNEL = 'channel'
        GROUP = 'group'

    kind = models.CharField(choices=Kind, max_length=7)
    name = models.CharField(max_length=60)
    owner = models.ForeignKey('users.User', on_delete=models.SET_NULL, null=True, related_name='+')

    class Meta:
        constraints = [
            models.UniqueConstraint(Lower('name'), condition=models.Q(kind='channel'), name='unique_chat_channel_name'),
        ]


class Membership(CreatedModified):
    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name='memberships')
    user = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    # A high water mark, valid even if the particular message is later deleted.
    last_read_message_id = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['room', 'user'], name='unique_chat_membership')]


class RoomMessage(CreatedModified):
    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name='messages')
    sender = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    content = models.TextField()
    edited_date = models.DateTimeField(blank=True, null=True)
    client_id = models.UUIDField(blank=True, null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['room', 'sender', 'client_id'], name='unique_chat_room_message_client_id')
        ]
        indexes = [models.Index(fields=['room', 'id'], name='chat_room_message_page_idx')]
