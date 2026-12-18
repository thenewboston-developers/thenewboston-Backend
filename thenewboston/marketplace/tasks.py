import logging

from django.utils import timezone

from thenewboston.project.celery import app

from .constants import SWEEP_BATCH_SIZE
from .models import TIMED_STATUSES, Bounty
from .services import process_timeout

logger = logging.getLogger(__name__)


@app.task(name='tasks.sweep_marketplace_bounties')
def sweep_marketplace_bounties():
    """Expire open bounties nobody was selected for, and send stalled work to staff.

    Bounded: one run handles at most `SWEEP_BATCH_SIZE` bounties, oldest timeout first, and the next run continues.
    Each bounty is locked and re-checked in its own transaction, so overlapping runs and retries are harmless, and one
    bounty that fails does not hold up the others.
    """
    now = timezone.now()
    due = (
        Bounty.objects.filter(status__in=TIMED_STATUSES, timeout_at__lte=now)
        .order_by('timeout_at', 'id')
        .values_list('id', flat=True)[:SWEEP_BATCH_SIZE]
    )
    processed = 0
    for bounty_id in list(due):
        try:
            if process_timeout(bounty_id, now=now):
                processed += 1
        except Exception:
            logger.exception('Could not process the timeout of bounty %s', bounty_id)
    return processed
