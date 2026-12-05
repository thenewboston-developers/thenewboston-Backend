from celery import shared_task

from .accounting import processing_enabled
from .services import delete_unsent_message_images, sweep_tournaments


@shared_task(name='tasks.sweep_tribes')
def sweep_tribes():
    if not processing_enabled():
        return 0
    return sweep_tournaments()


@shared_task(name='tasks.delete_unsent_tribes_message_images')
def delete_unsent_tribes_message_images():
    return delete_unsent_message_images()
