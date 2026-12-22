from django.db import transaction
from django.db.models.signals import post_delete

from thenewboston.general.enums import NotificationType
from thenewboston.notifications.models import Notification

from .models import Room, RoomMessage, RoomMessageComment, RoomMessageImage


def delete_file_on_commit(image):
    storage, name = image.storage, image.name

    if name:
        transaction.on_commit(lambda: storage.delete(name), robust=True)


def delete_image_file(sender, instance, **kwargs):
    delete_file_on_commit(instance.image)


def delete_avatar_file(sender, instance, **kwargs):
    delete_file_on_commit(instance.avatar)


def delete_message_notifications(sender, instance, **kwargs):
    Notification.objects.filter(
        payload__notification_type=NotificationType.CHAT_ROOM_ACTIVITY.value,
        payload__message_id=instance.pk,
    ).delete()


def delete_comment_notifications(sender, instance, **kwargs):
    Notification.objects.filter(
        payload__notification_type=NotificationType.CHAT_ROOM_ACTIVITY.value,
        payload__comment_id=instance.pk,
    ).delete()


def connect_signals():
    post_delete.connect(delete_avatar_file, sender=Room, dispatch_uid='chat_rooms.delete_avatar_file')
    post_delete.connect(delete_image_file, sender=RoomMessageImage, dispatch_uid='chat_rooms.delete_image_file')
    post_delete.connect(
        delete_message_notifications, sender=RoomMessage, dispatch_uid='chat_rooms.delete_message_notifications'
    )
    post_delete.connect(
        delete_comment_notifications, sender=RoomMessageComment, dispatch_uid='chat_rooms.delete_comment_notifications'
    )
