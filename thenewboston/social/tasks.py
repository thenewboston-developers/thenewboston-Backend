import logging
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from thenewboston.general.utils.previews import make_preview
from thenewboston.project.celery import app

from .constants import POST_IMAGE_PREVIEW_SIZE, UNATTACHED_POST_IMAGE_LIFETIME
from .models import PostImage

logger = logging.getLogger(__name__)


def _prepare_preview(row):
    with row.image.open('rb') as source:
        preview = make_preview(source.read(), max_size=POST_IMAGE_PREVIEW_SIZE)
    if preview.file:
        row.thumbnail.save(preview.file.name, preview.file, save=False)

    # A post may have changed or disappeared while the worker was reading the original from storage.
    saved = PostImage.objects.filter(pk=row.pk, image=row.image.name, width__isnull=True).update(
        width=preview.width, height=preview.height, thumbnail=row.thumbnail.name, preview_retry_at=None
    )
    if not saved:
        row.discard_preview()


@app.task(name='tasks.prepare_post_previews')
def prepare_post_previews_task():
    """Prioritize new posts while gradually filling in older images without delaying uploads or feed reads."""
    now = timezone.now()
    pending = PostImage.objects.filter(
        Q(preview_retry_at__isnull=True) | Q(preview_retry_at__lte=now), width__isnull=True, post__isnull=False
    )
    for row in pending.order_by('-id')[:10]:
        # Claim via a short lease. Don't hold database locks while doing image or network I/O.
        if not pending.filter(pk=row.pk, image=row.image.name).update(preview_retry_at=now + timedelta(minutes=10)):
            continue
        try:
            _prepare_preview(row)
        except Exception:
            logger.warning('Could not prepare post image %s', row.pk, exc_info=True)
            PostImage.objects.filter(pk=row.pk, image=row.image.name, width__isnull=True).update(
                preview_retry_at=now + timedelta(hours=24)
            )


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
