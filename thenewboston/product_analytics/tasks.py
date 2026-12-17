import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from thenewboston.project.celery import app

from .client import get_client
from .models import AnalyticsEvent

logger = logging.getLogger(__name__)


@transaction.atomic
def _reserve_events(only_event_id):
    now = timezone.now()
    pending = AnalyticsEvent.objects.filter(delivered_at__isnull=True, next_attempt_at__lte=now)
    if only_event_id is not None:
        pending = pending.filter(pk=only_event_id)
    events = list(pending.select_for_update(skip_locked=True).order_by('next_attempt_at')[:20])

    # Release row locks before HTTP. Allow ample time for 20 synchronous captures (3s timeout each).
    # If the worker exits, the same event UUIDs become eligible again when the reservation expires.
    reserved_until = now + timedelta(minutes=5)
    AnalyticsEvent.objects.filter(pk__in=[event.pk for event in events]).update(next_attempt_at=reserved_until)
    return events, reserved_until


@app.task(name='tasks.deliver_product_analytics')
def deliver_product_analytics(only_event_id=None):
    client = get_client()
    if not settings.POSTHOG_ENABLED or client is None:
        return 0
    events, reserved_until = _reserve_events(only_event_id)
    delivered = []
    failed = []
    for event in events:
        if timezone.now() >= reserved_until:
            break
        event.attempts += 1
        try:
            result = client.capture(
                event.event,
                distinct_id=event.distinct_id,
                properties=event.properties,
                timestamp=event.occurred_at,
                uuid=str(event.pk),
                options={'process_person_profile': event.properties.get('auth_state') == 'authenticated'},
            )
            if not result:
                raise RuntimeError('Analytics event was not acknowledged')
            event.delivered_at = timezone.now()
            delivered.append(event)
        except Exception:
            # No payload or identity in failure logs. The original timestamp/UUID survive retry.
            logger.warning('Analytics delivery failed for outbox event %s', event.pk)
            event.next_attempt_at = timezone.now() + timedelta(seconds=min(3600, 15 * 2 ** min(event.attempts, 8)))
            failed.append(event)

    # A delayed worker must not overwrite a newer worker's result or reservation.
    reserved = AnalyticsEvent.objects.filter(delivered_at__isnull=True, next_attempt_at=reserved_until)
    count = reserved.bulk_update(delivered, ['attempts', 'delivered_at', 'next_attempt_at'])
    reserved.bulk_update(failed, ['attempts', 'next_attempt_at'])
    return count
