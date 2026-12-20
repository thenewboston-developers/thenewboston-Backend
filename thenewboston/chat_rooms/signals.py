from django.db import transaction
from django.db.models.signals import post_delete

from .models import RoomMessageImage


def delete_image_file(sender, instance, **kwargs):
    """The file goes with its row, however the row went: with its message, its channel or the account of its sender."""
    storage, name = instance.image.storage, instance.image.name

    if name:
        transaction.on_commit(lambda: storage.delete(name), robust=True)


def connect_signals():
    post_delete.connect(delete_image_file, sender=RoomMessageImage, dispatch_uid='chat_rooms.delete_image_file')
