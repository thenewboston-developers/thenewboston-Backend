import logging

from django.utils import timezone

from thenewboston.general.utils.previews import refresh_previews
from thenewboston.project.celery import app

from .constants import POST_IMAGE_PREVIEW_SIZE, UNATTACHED_POST_IMAGE_LIFETIME
from .models import PostImage

logger = logging.getLogger(__name__)


@app.task(name='tasks.delete_unattached_post_images')
def delete_unattached_post_images_task():
    """Delete the images that were uploaded for a post but never became part of one, together with their files."""
    cutoff = timezone.now() - UNATTACHED_POST_IMAGE_LIFETIME
    expired_images = PostImage.objects.filter(post__isnull=True, created_date__lt=cutoff)

    for post_image in expired_images.iterator():
        # The row goes first and only while it is still unattached, so a post that claims the image at this very
        # moment either keeps it with its file or does not get it at all
        deleted_count, _ = PostImage.objects.filter(pk=post_image.pk, post__isnull=True).delete()
        if not deleted_count:
            continue

        try:
            post_image.image.storage.delete(post_image.image.name)
        except Exception:
            logger.warning('Unable to delete the file of unattached post image %s', post_image.pk, exc_info=True)


@app.task(name='tasks.generate_post_image_previews')
def generate_post_image_previews_task():
    """Make the small versions that posts show, a few at a time to leave the server room for its other work."""
    refresh_previews(
        PostImage.objects.filter(post__isnull=False),
        image_field='image',
        limit=10,
        max_size=POST_IMAGE_PREVIEW_SIZE,
        preview_field='preview',
        save_size=True,
    )
