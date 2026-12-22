from django.db import transaction
from django.db.models.signals import post_delete

from .models import Room, RoomMessageImage


def delete_file_on_commit(image):
    storage, name = image.storage, image.name

    if name:
        transaction.on_commit(lambda: storage.delete(name), robust=True)


def delete_image_file(sender, instance, **kwargs):
    delete_file_on_commit(instance.image)


def delete_avatar_file(sender, instance, **kwargs):
    delete_file_on_commit(instance.avatar)


def connect_signals():
    post_delete.connect(delete_avatar_file, sender=Room, dispatch_uid='chat_rooms.delete_avatar_file')
    post_delete.connect(delete_image_file, sender=RoomMessageImage, dispatch_uid='chat_rooms.delete_image_file')
