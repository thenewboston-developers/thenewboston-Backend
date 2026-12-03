from celery import shared_task

from .accounting import processing_enabled
from .services import sweep_tournaments


@shared_task(name='tasks.sweep_tribes')
def sweep_tribes():
    if not processing_enabled():
        return 0
    return sweep_tournaments()
