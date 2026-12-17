from thenewboston.general.utils.previews import refresh_previews
from thenewboston.project.celery import app

from .constants import AVATAR_THUMBNAIL_SIZE
from .models import User


@app.task(name='tasks.generate_avatar_thumbnails')
def generate_avatar_thumbnails_task():
    """Make the small avatars that lists show. Most avatars are far larger than that, some are over a megabyte."""
    refresh_previews(
        User.objects.all(),
        image_field='avatar',
        limit=20,
        max_size=AVATAR_THUMBNAIL_SIZE,
        preview_field='avatar_thumbnail',
    )
