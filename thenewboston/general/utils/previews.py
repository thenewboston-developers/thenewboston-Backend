import logging
import uuid
from io import BytesIO
from typing import NamedTuple

from botocore.exceptions import BotoCoreError
from django.core.files.base import ContentFile
from django.db.models import F
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

# Decoding takes about 4 bytes of memory per pixel, and the worker shares a small server with the API
MAX_PIXELS = 25_000_000
RGB_MODES = {'P', 'RGB', 'RGBA'}
RESIZABLE_MODES = {'L', 'LA', 'RGB', 'RGBA'}
ROTATED_ORIENTATIONS = {5, 6, 7, 8}
WEBP_QUALITY = 80


class Preview(NamedTuple):
    # None when the image has no smaller version worth serving, so it is shown as it was uploaded
    file: ContentFile | None
    height: int
    width: int


def make_preview(data: bytes, *, max_size: int) -> Preview:
    """Return a copy of an image that fits in a `max_size` square, and the size the image itself is shown at."""
    with Image.open(BytesIO(data)) as image:
        width, height = image.size
        if image.getexif().get(0x0112) in ROTATED_ORIENTATIONS:
            width, height = height, width

        # Lets a JPEG be decoded at close to the size that is needed. Does nothing to other formats.
        image.draft('RGB', (max_size, max_size))
        # One frame cannot stand in for an animation
        if getattr(image, 'is_animated', False) or image.width * image.height > MAX_PIXELS:
            return Preview(file=None, height=height, width=width)

        # The preview is in RGB, so a profile for any other color space (such as CMYK) would distort it
        icc_profile = image.info.get('icc_profile') if image.mode in RGB_MODES else None
        # Resized before anything else that copies the image, to hold as little of the full size in memory as possible
        preview = image
        if image.mode not in RESIZABLE_MODES or 'transparency' in image.info:
            preview = image.convert('RGBA' if image.has_transparency_data else 'RGB')
        preview.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
        ImageOps.exif_transpose(preview, in_place=True)

        buffer = BytesIO()
        preview.save(buffer, format='WEBP', icc_profile=icc_profile, quality=WEBP_QUALITY)

    content = buffer.getvalue()
    file = ContentFile(content, f'{uuid.uuid4()}.webp') if len(content) < len(data) else None
    return Preview(file=file, height=height, width=width)


def refresh_previews(queryset, *, image_field: str, limit: int, max_size: int, preview_field: str, save_size=False):
    """
    Make the previews that are missing or were made from a file that has been replaced since, newest rows first.

    `<preview_field>_source` keeps the name of the file a preview was made from. Comparing it with the name of the
    current file finds new images, replaced images and images from before previews existed alike. An image that cannot
    be read is recorded the same way, without a preview, so it is not tried again and again.
    """
    source_field = f'{preview_field}_source'
    outdated = queryset.exclude(**{image_field: ''}).exclude(**{source_field: F(image_field)}).order_by('-pk')[:limit]

    for instance in outdated:
        image = getattr(instance, image_field)
        preview = None

        try:
            with image.storage.open(image.name) as file:
                preview = make_preview(file.read(), max_size=max_size)
        except BotoCoreError:
            # The storage could not be reached. Nothing is wrong with the image, so leave it for the next run.
            logger.warning('Unable to reach the storage for image previews', exc_info=True)
            return
        except Exception:
            logger.warning('Unable to make a preview of %s', image.name, exc_info=True)

        values = {preview_field: '', source_field: image.name}
        if preview and save_size:
            values |= {'height': preview.height, 'width': preview.width}
        if preview and preview.file:
            field = instance._meta.get_field(preview_field)
            values[preview_field] = field.storage.save(
                field.generate_filename(instance, preview.file.name), preview.file
            )

        # Only while the file is still the one that was read. `update()` leaves `modified_date` alone.
        type(instance).objects.filter(pk=instance.pk, **{image_field: image.name}).update(**values)
