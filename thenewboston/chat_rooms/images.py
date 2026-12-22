"""Chat images: bounded, turned upright and stored without what a camera wrote into the file."""

from io import BytesIO
from uuid import uuid4

from django.core.files.base import ContentFile
from PIL import Image, ImageOps, UnidentifiedImageError
from rest_framework.exceptions import ValidationError

FORMATS = {'JPEG', 'PNG', 'WEBP'}
MAX_BYTES = 10 * 1024 * 1024
# The longer side of what is stored. Enough for a full screen, and a fraction of what a phone camera produces.
MAX_EDGE = 1600
AVATAR_EDGE = 128
# Decoding takes several bytes of memory per pixel, on a server that is shared with everything else
MAX_PIXELS = 25_000_000
INVALID = 'Choose a valid JPEG, PNG or WebP image.'


def prepare_image(image, *, avatar=False):
    """
    Returns the picture as a JPEG no larger than `MAX_EDGE` on a side, with its width and height. Where a photo was
    taken and with what is left out, since a public channel is no place for it.
    """
    field = 'avatar' if avatar else 'image'
    if image.size > MAX_BYTES:
        raise ValidationError({field: ['Choose an image no larger than 10 MB.']})

    try:
        image.seek(0)
        with Image.open(image) as source:
            if source.format not in FORMATS:
                raise ValidationError({field: ['Choose a JPEG, PNG or WebP image.']})

            # Lets a JPEG be decoded at close to the size that is kept. Does nothing to the other formats.
            if not avatar:
                source.draft('RGB', (MAX_EDGE, MAX_EDGE))
            if source.width * source.height > MAX_PIXELS:
                raise ValidationError({field: ['Choose an image with no more than 25 million pixels.']})

            # Made smaller before it is turned, so the full size is held in memory only once
            source.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
            picture = ImageOps.exif_transpose(source).convert('RGBA')
            if avatar:
                # A single small, center-cropped file serves the header and every row in the channel list.
                picture = ImageOps.fit(picture, (AVATAR_EDGE, AVATAR_EDGE), method=Image.Resampling.LANCZOS)
            # A see-through picture gets the white of the page it is shown on
            flat = Image.new('RGB', picture.size, 'white')
            flat.paste(picture, mask=picture.getchannel('A'))
            output = BytesIO()
            flat.save(output, format='JPEG', optimize=True, quality=85)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as error:
        raise ValidationError({field: [INVALID]}) from error

    return ContentFile(output.getvalue(), name=f'{uuid4()}.jpg'), flat.width, flat.height
