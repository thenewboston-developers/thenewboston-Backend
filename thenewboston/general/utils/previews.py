import logging
import uuid
from io import BytesIO
from typing import NamedTuple

from botocore.exceptions import BotoCoreError
from django.core.files.base import ContentFile
from django.db.models import F
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

# Decoding and resizing take up to about 12 bytes of memory per pixel, and the worker shares a small server with the API
MAX_PIXELS = 12_000_000
ORIENTATION_TAG = 0x0112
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
        # Lets a JPEG be decoded at close to the size that is needed. Does nothing to other formats.
        image.draft('RGB', (max_size, max_size))
        # Checked before anything that decodes the image
        is_too_large = image.width * image.height > MAX_PIXELS

        # A PNG is decoded in search of its EXIF data unless that came first, so an oversized one is taken as upright
        has_cheap_exif = image.format != 'PNG' or 'exif' in image.info
        if (has_cheap_exif or not is_too_large) and image.getexif().get(ORIENTATION_TAG) in ROTATED_ORIENTATIONS:
            width, height = height, width

        # One frame cannot stand in for an animation. An MPO is a photo that comes with another version of itself.
        is_animated = getattr(image, 'is_animated', False) and image.format != 'MPO'
        # Pillow clips grayscale of more than 8 bits per pixel to white instead of scaling it
        is_deep_grayscale = image.mode.startswith(('F', 'I'))
        if is_animated or is_deep_grayscale or is_too_large:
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


def _read(image) -> bytes | None:
    """Return the content of an image field, or None when its file is gone."""
    try:
        with image.storage.open(image.name) as file:
            return file.read()
    except FileNotFoundError:
        logger.warning('The file %s is gone, so it gets no preview', image.name)
        return None


def refresh_previews(queryset, *, image_field: str, limit: int, max_size: int, preview_field: str, save_size=False):
    """
    Make the previews that are missing or were made from a file that has been replaced since, newest rows first.

    `<preview_field>_source` keeps the name of the file a preview was made from. Comparing it with the name of the
    current file finds new images, replaced images and images from before previews existed alike. An image that cannot
    be decoded is recorded the same way, without a preview, so it is not tried again and again. Trouble with the storage
    says nothing about the image, which is then left for the next run.
    """
    source_field = f'{preview_field}_source'
    outdated = queryset.exclude(**{image_field: ''}).exclude(**{source_field: F(image_field)}).order_by('-pk')[:limit]

    for instance in outdated:
        image = getattr(instance, image_field)
        # Only while the file is still the one that was read. `update()` leaves `modified_date` alone.
        current = type(instance).objects.filter(pk=instance.pk, **{image_field: image.name})

        try:
            data = _read(image)
        except BotoCoreError:
            logger.warning('Unable to reach the storage for image previews', exc_info=True)
            return
        except Exception:
            logger.warning('Unable to read %s for a preview', image.name, exc_info=True)
            continue

        # Recorded up front, so an image that takes the worker down with it is not the first one to be tried again
        current.update(**{preview_field: '', source_field: image.name})
        if data is None:
            continue

        try:
            preview = make_preview(data, max_size=max_size)
        except Exception:
            logger.warning('Unable to make a preview of %s', image.name, exc_info=True)
            continue

        values = {'height': preview.height, 'width': preview.width} if save_size else {}
        if preview.file:
            field = instance._meta.get_field(preview_field)
            try:
                name = field.generate_filename(instance, preview.file.name)
                values[preview_field] = field.storage.save(name, preview.file)
            except Exception:
                logger.warning('Unable to store a preview of %s', image.name, exc_info=True)
                current.update(**{source_field: ''})
                return

        if values:
            current.update(**values)
