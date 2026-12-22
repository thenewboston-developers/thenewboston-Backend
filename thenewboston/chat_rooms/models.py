from django.db import models
from django.db.models.functions import Lower

from thenewboston.general.models import CreatedModified


class Room(CreatedModified):
    class Kind(models.TextChoices):
        CHANNEL = 'channel'
        GROUP = 'group'

    kind = models.CharField(choices=Kind, max_length=7)
    name = models.CharField(max_length=60)
    # Database defaults also cover rooms created by older servers during a rolling deployment.
    description = models.CharField(max_length=500, blank=True, default='', db_default='')
    avatar = models.ImageField(upload_to='chat/avatars/', blank=True, default='', db_default='')
    owner = models.ForeignKey('users.User', on_delete=models.SET_NULL, null=True, related_name='+')

    class Meta:
        constraints = [
            models.UniqueConstraint(Lower('name'), condition=models.Q(kind='channel'), name='unique_chat_channel_name'),
        ]


class Membership(CreatedModified):
    class Role(models.TextChoices):
        MEMBER = 'member'
        # Appointed by the owner of a channel to help keep it in order
        MODERATOR = 'moderator'

    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name='memberships')
    user = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    # The database fills it in too, for the code that runs while a deploy is under way and does not know the column
    role = models.CharField(choices=Role, db_default=Role.MEMBER, default=Role.MEMBER, max_length=9)
    # A high water mark, valid even if the particular message is later deleted.
    last_read_message_id = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['room', 'user'], name='unique_chat_membership')]


class RoomMessage(CreatedModified):
    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name='messages')
    sender = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    # Empty when the message is made of images only
    content = models.TextField(blank=True)
    edited_date = models.DateTimeField(blank=True, null=True)
    client_id = models.UUIDField(blank=True, null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['room', 'sender', 'client_id'], name='unique_chat_room_message_client_id')
        ]
        indexes = [models.Index(fields=['room', 'id'], name='chat_room_message_page_idx')]


class RoomMessageComment(CreatedModified):
    message = models.ForeignKey(RoomMessage, on_delete=models.CASCADE, related_name='comments')
    sender = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    content = models.TextField()
    edited_date = models.DateTimeField(blank=True, null=True)
    client_id = models.UUIDField(blank=True, null=True)
    mentioned_users = models.ManyToManyField('users.User', related_name='+', blank=True)
    price_amount = models.PositiveBigIntegerField(blank=True, null=True)
    price_currency = models.ForeignKey('currencies.Currency', blank=True, null=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ('created_date', 'id')
        constraints = [
            models.UniqueConstraint(fields=['message', 'sender', 'client_id'], name='unique_chat_comment_client_id'),
        ]


class RoomMessageLike(CreatedModified):
    message = models.ForeignKey(RoomMessage, on_delete=models.CASCADE, related_name='likes')
    user = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['message', 'user'], name='unique_chat_message_like')]


class RoomMessageReaction(CreatedModified):
    message = models.ForeignKey(RoomMessage, on_delete=models.CASCADE, related_name='reactions')
    user = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    emoji = models.CharField(max_length=32)

    class Meta:
        ordering = ('created_date', 'id')
        constraints = [
            models.UniqueConstraint(fields=['message', 'user', 'emoji'], name='unique_chat_message_reaction'),
        ]


class RoomMessageImage(CreatedModified):
    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name='+')
    uploader = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    # Images are uploaded one request at a time before the message is sent, so an image has no message until one lists
    # it. Images that never get one are removed by `delete_unsent_room_images`.
    message = models.ForeignKey(RoomMessage, on_delete=models.CASCADE, related_name='images', blank=True, null=True)
    image = models.ImageField(upload_to='chat/')
    # Known from the start, so a page keeps room for the image before it has loaded
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ('position', 'id')
        indexes = [
            models.Index(
                fields=['created_date'], condition=models.Q(message__isnull=True), name='unsent_chat_room_image_idx'
            ),
        ]


class RoomRestriction(CreatedModified):
    """What the moderators of a channel hold against one user: no writing for a while (mute), or no place in it (ban)."""

    class Kind(models.TextChoices):
        BAN = 'ban'
        MUTE = 'mute'

    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name='restrictions')
    user = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    kind = models.CharField(choices=Kind, max_length=4)
    reason = models.CharField(blank=True, max_length=200)
    created_by = models.ForeignKey('users.User', on_delete=models.SET_NULL, null=True, related_name='+')
    # Without one it lasts until a moderator lifts it. One that has passed counts for nothing and is replaced by the
    # next restriction of the user.
    expires_date = models.DateTimeField(blank=True, null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['room', 'user'], name='unique_chat_room_restriction')]


class MessageReport(CreatedModified):
    """A message that someone asked the moderators of its channel to look at. It goes when the message does."""

    class Reason(models.TextChoices):
        HARASSMENT = 'harassment'
        INAPPROPRIATE = 'inappropriate'
        OTHER = 'other'
        SPAM = 'spam'

    message = models.ForeignKey(RoomMessage, on_delete=models.CASCADE, related_name='reports')
    reporter = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='+')
    reason = models.CharField(choices=Reason, max_length=13)
    details = models.CharField(blank=True, max_length=300)
    # Closed once a moderator decided to leave the message where it is
    is_open = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['message', 'reporter'], name='unique_chat_message_report')]


class ModerationAction(CreatedModified):
    """One line of the record of what the moderators of a channel did, for the other moderators to read."""

    class Kind(models.TextChoices):
        ADD_MODERATOR = 'add_moderator'
        BAN = 'ban'
        DELETE_COMMENT = 'delete_comment'
        DELETE_MESSAGE = 'delete_message'
        DISMISS_REPORTS = 'dismiss_reports'
        MUTE = 'mute'
        REMOVE_MODERATOR = 'remove_moderator'
        UNBAN = 'unban'
        UNMUTE = 'unmute'

    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name='moderation_actions')
    moderator = models.ForeignKey('users.User', on_delete=models.SET_NULL, null=True, related_name='+')
    # Whom it was about: the user who was muted, or who wrote the message that was deleted
    target = models.ForeignKey('users.User', on_delete=models.SET_NULL, null=True, related_name='+')
    kind = models.CharField(choices=Kind, max_length=16)
    # The reason that was given, or the start of the message that was deleted
    detail = models.CharField(blank=True, max_length=300)

    class Meta:
        indexes = [models.Index(fields=['room', 'id'], name='chat_moderation_action_idx')]
