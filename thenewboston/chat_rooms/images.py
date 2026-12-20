"""Pictures of chat messages: bounded, turned upright and stored without what a camera wrote into the file."""

from io import BytesIO
from uuid import uuid4

from django.core.files.base import ContentFile
from PIL import Image, ImageOps, UnidentifiedImageError
from rest_framework.exceptions import ValidationError

FORMATS = {'JPEG', 'PNG', 'WEBP'}
MAX_BYTES = 10 * 1024 * 1024
# The longer side of what is stored. Enough for a full screen, and a fraction of what a phone camera produces.
MAX_EDGE = 1600
# Decoding takes several bytes of memory per pixel, on a server that is shared with everything else
MAX_PIXELS = 25_000_000
INVALID = 'Choose a valid JPEG, PNG or WebP image.'


def prepare_image(image):
    """
    Returns the picture as a JPEG no larger than `MAX_EDGE` on a side, with its width and height. Where a photo was
    taken and with what is left out, since a public channel is no place for it.
    """
    if image.size > MAX_BYTES:
        raise ValidationError({'image': ['Choose an image no larger than 10 MB.']})

    try:
        image.seek(0)
        with Image.open(image) as source:
            if source.format not in FORMATS:
                raise ValidationError({'image': ['Choose a JPEG, PNG or WebP image.']})

            # Lets a JPEG be decoded at close to the size that is kept. Does nothing to the other formats.
            source.draft('RGB', (MAX_EDGE, MAX_EDGE))
            if source.width * source.height > MAX_PIXELS:
                raise ValidationError({'image': ['Choose an image with no more than 25 million pixels.']})

            # Made smaller before it is turned, so the full size is held in memory only once
            source.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
            picture = ImageOps.exif_transpose(source).convert('RGBA')
            # A see-through picture gets the white of the page it is shown on
            flat = Image.new('RGB', picture.size, 'white')
            flat.paste(picture, mask=picture.getchannel('A'))
            output = BytesIO()
            flat.save(output, format='JPEG', optimize=True, quality=85)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as error:
        raise ValidationError({'image': [INVALID]}) from error

    return ContentFile(output.getvalue(), name=f'{uuid4()}.jpg'), flat.width, flat.height
