from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from freezegun import freeze_time

from thenewboston.product_analytics.models import AnalyticsEvent
from thenewboston.product_analytics.tasks import deliver_product_analytics


@pytest.fixture
def analytics_client(settings):
    settings.POSTHOG_ENABLED = True
    with patch('thenewboston.product_analytics.tasks.get_client') as get_client:
        yield get_client.return_value


def test_outbox_queries_are_batched_and_retries_are_independent(analytics_client):
    now = timezone.now()
    events = AnalyticsEvent.objects.bulk_create(
        [
            AnalyticsEvent(
                key=str(i), event='test', distinct_id='test', next_attempt_at=now - timedelta(seconds=21 - i)
            )
            for i in range(21)
        ]
    )
    analytics_client.capture.side_effect = [ConnectionError(), None] + ['ack'] * 18

    with freeze_time(now), CaptureQueriesContext(connection) as queries:
        assert deliver_product_analytics() == 18

    # Select, reserve, mark successes and schedule retries, irrespective of the number of events.
    assert len([query for query in queries if AnalyticsEvent._meta.db_table in query['sql']]) == 4
    assert [call.kwargs['uuid'] for call in analytics_client.capture.call_args_list] == [
        str(event.pk) for event in events[:20]
    ]
    assert AnalyticsEvent.objects.filter(delivered_at=now, attempts=1).count() == 18
    assert AnalyticsEvent.objects.filter(attempts=1, next_attempt_at=now + timedelta(seconds=30)).count() == 2
    assert AnalyticsEvent.objects.filter(pk=events[-1].pk, attempts=0).exists()


@pytest.mark.django_db(transaction=True)
def test_worker_sends_outside_transaction_and_skips_reserved_events(analytics_client):
    event = AnalyticsEvent.objects.create(key='target', event='test', distinct_id='test')
    other = AnalyticsEvent.objects.create(key='other', event='test', distinct_id='test')
    concurrent = Mock()

    def capture(*args, **kwargs):
        assert not connection.in_atomic_block
        with patch('thenewboston.product_analytics.tasks.get_client', return_value=concurrent):
            assert deliver_product_analytics() == 1
        return 'ack'

    analytics_client.capture.side_effect = capture
    assert deliver_product_analytics(str(event.pk)) == 1
    assert analytics_client.capture.call_args.kwargs['uuid'] == str(event.pk)
    assert concurrent.capture.call_args.kwargs['uuid'] == str(other.pk)
    assert AnalyticsEvent.objects.filter(delivered_at__isnull=False, attempts=1).count() == 2


def test_expired_worker_cannot_overwrite_a_newer_retry(analytics_client):
    event = AnalyticsEvent.objects.create(key='target', event='test', distinct_id='test')
    concurrent = Mock()
    concurrent.capture.return_value = None

    def capture(*args, **kwargs):
        event.refresh_from_db()
        with (
            freeze_time(event.next_attempt_at + timedelta(seconds=1)),
            patch('thenewboston.product_analytics.tasks.get_client', return_value=concurrent),
        ):
            deliver_product_analytics()
        return 'ack'

    analytics_client.capture.side_effect = capture
    assert deliver_product_analytics() == 0
    assert concurrent.capture.call_args == analytics_client.capture.call_args
    event.refresh_from_db()
    assert event.delivered_at is None and event.attempts == 1
    assert event.next_attempt_at > timezone.now()
