from datetime import timedelta

from django.utils import timezone

from thenewboston.project.celery import app

from .models import RoomMessageImage

UNSENT_IMAGE_LIFETIME = timedelta(hours=24)


@app.task(name='tasks.delete_unsent_room_images')
def delete_unsent_room_images_task():
    """Deletes the images that were uploaded for a message but never sent with one. Their files go with them."""
    cutoff = timezone.now() - UNSENT_IMAGE_LIFETIME
    expired = RoomMessageImage.objects.filter(message__isnull=True, created_date__lt=cutoff)
    deleted = 0

    for image in expired.iterator():
        # Only while it is still unsent, so a message that lists the image at this very moment keeps it
        removed, _ = RoomMessageImage.objects.filter(pk=image.pk, message__isnull=True).delete()
        deleted += removed

    return deleted
