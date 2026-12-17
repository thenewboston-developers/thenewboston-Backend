import logging
from datetime import timedelta
from io import BytesIO
from uuid import uuid4

from django.core.files.base import ContentFile
from django.db.models import Q
from django.utils import timezone
from PIL import Image, ImageOps

from thenewboston.project.celery import app

from .constants import UNATTACHED_POST_IMAGE_LIFETIME
from .models import PostImage

logger = logging.getLogger(__name__)


def _prepare_preview(row):
    with row.image.open('rb') as source, Image.open(source) as image:
        width, height = image.size
        if image.getexif().get(274) in {5, 6, 7, 8}:
            width, height = height, width
        # Keep animation and transparency intact. Avoid decoding very large originals on the shared worker.
        if max(width, height) > 960 and width * height <= 24_000_000 and not getattr(image, 'is_animated', False):
            image.thumbnail((960, 960), Image.Resampling.LANCZOS)
            preview = ImageOps.exif_transpose(image)
            output = BytesIO()
            preview.save(output, 'WEBP', quality=82, method=3)
            if output.tell() < source.size:
                row.thumbnail.save(f'{uuid4()}.webp', ContentFile(output.getvalue()), save=False)

    # A post may have changed or disappeared while the worker was reading the original from storage.
    saved = PostImage.objects.filter(pk=row.pk, image=row.image.name, width__isnull=True).update(
        width=width, height=height, thumbnail=row.thumbnail.name, preview_retry_at=None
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
