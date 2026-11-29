from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.test import RequestFactory

from thenewboston.product_analytics.context import current_request
from thenewboston.product_analytics.events import record_privacy_choice
from thenewboston.product_analytics.game_context import remember_identity, saved_identity
from thenewboston.product_analytics.models import GameAnalyticsContext

pytestmark = pytest.mark.django_db


@contextmanager
def actor_request(user_id, **headers):
    request = RequestFactory().get('/', **headers)
    request.user = SimpleNamespace(pk=user_id, is_authenticated=True)
    token = current_request.set(request)
    try:
        yield
    finally:
        current_request.reset(token)


def test_only_own_request_can_create_or_refresh_a_snapshot():
    assert not remember_identity('round:1', 1)['enabled']
    assert not saved_identity('missing')['enabled']
    with actor_request(2):
        assert not remember_identity('round:1', 1)['enabled']
    assert not GameAnalyticsContext.objects.exists()
    with actor_request(1):
        assert remember_identity('round:1', 1)['enabled']
    with actor_request(2):
        assert not remember_identity('round:1', 2)['enabled']
    assert saved_identity('round:1')['user_id'] == 1


def test_background_work_preserves_internal_identity_without_extending_browser_session():
    session_id = str(uuid4())
    with actor_request(1, HTTP_X_POSTHOG_SESSION_ID=session_id, HTTP_X_POSTHOG_INTERNAL_TRAFFIC='1'):
        remember_identity('round:1', 1)
    assert saved_identity('round:1')['session_id'] == session_id
    identity = saved_identity('round:1', background=True)
    assert identity['session_id'] == ''
    assert identity['distinct_id'] == '1'
    assert identity['internal_traffic']
    with actor_request(1):
        remember_identity('round:1', 1)
    assert saved_identity('round:1')['internal_traffic']


@pytest.mark.parametrize('header', ['HTTP_X_POSTHOG_OPT_OUT', 'HTTP_DNT'])
def test_opt_out_blocks_due_work_immediately_and_persists_for_all_owned_jobs(header):
    for user_id in (1, 2):
        with actor_request(user_id):
            remember_identity(f'round:{user_id}', user_id)
            remember_identity(f'queue:{user_id}', user_id)
    with actor_request(1, **{header: '1'}):
        assert not saved_identity('round:1', background=True)['enabled']
        assert saved_identity('round:2', background=True)['enabled']
        record_privacy_choice()
    assert not saved_identity('round:1')['enabled']
    assert not saved_identity('queue:1')['enabled']
    assert saved_identity('round:2')['enabled']
