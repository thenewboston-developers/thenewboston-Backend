from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import DatabaseError, transaction
from model_bakery import baker
from rest_framework.test import APIClient

from thenewboston.product_analytics.models import AnalyticsEvent
from thenewboston.social.models import Comment, Follower, Post, PostLike

pytestmark = pytest.mark.django_db
EVENTS = ('post_created', 'comment_created', 'user_followed', 'post_liked')


@pytest.fixture(autouse=True)
def analytics_enabled(settings):
    settings.POSTHOG_ENABLED = True


@pytest.fixture
def social_actions(bucky, dmitry):
    post = baker.make(Post, owner=dmitry, content='Private analytics test content')
    return {
        'post_created': ('/api/posts', {'content': 'Do not send my post text to analytics'}, Post),
        'comment_created': (
            '/api/comments',
            {'content': 'Do not send my comment text to analytics', 'post': post.pk},
            Comment,
        ),
        'user_followed': ('/api/followers', {'following': dmitry.pk}, Follower),
        'post_liked': (f'/api/posts/{post.pk}/like', {}, PostLike),
    }


@pytest.fixture
def client(bucky):
    client = APIClient()
    client.force_authenticate(bucky)
    client.credentials(HTTP_X_POSTHOG_DISTINCT_ID=str(uuid4()), HTTP_X_POSTHOG_SESSION_ID=str(uuid4()))
    return client


@pytest.mark.parametrize('event_name', EVENTS)
def test_success_records_actor_session_and_safe_properties(event_name, social_actions, client, bucky, dmitry):
    path, payload, model = social_actions[event_name]
    response = client.post(path, payload, format='json')
    assert response.status_code == 201, response.data
    action = model.objects.get(pk=response.data['id'])
    event = AnalyticsEvent.objects.get()
    assert event.event == event_name
    assert event.distinct_id == str(bucky.pk)
    assert event.occurred_at == action.created_date
    expected = {
        'analytics_version': 1,
        'event_source': 'server',
        'auth_state': 'authenticated',
        'internal_traffic': False,
        '$session_id': client._credentials['HTTP_X_POSTHOG_SESSION_ID'],
        'user_id': bucky.pk,
        'profile_url': f'https://thenewboston.net/profile/{bucky.pk}',
        '$set': {
            'user_id': bucky.pk,
            'username': bucky.username,
            'profile_url': f'https://thenewboston.net/profile/{bucky.pk}',
        },
    }
    if event_name == 'user_followed':
        expected['follow_id'] = action.pk
    else:
        expected.update(post_id=action.pk if event_name == 'post_created' else action.post_id, is_transfer=False)
    if event_name == 'comment_created':
        expected.update(comment_id=action.pk, has_tip=False)
    assert event.properties == expected
    assert dmitry.username not in str(event.properties)
    assert bucky.email not in str(event.properties)


@pytest.mark.parametrize('event_name', EVENTS)
@pytest.mark.parametrize('privacy', ['opt_out', 'dnt', 'disabled'])
def test_privacy_choice_suppresses_events_without_blocking_action(
    event_name, privacy, social_actions, client, settings
):
    if privacy == 'disabled':
        settings.POSTHOG_ENABLED = False
    else:
        header = 'HTTP_DNT' if privacy == 'dnt' else 'HTTP_X_POSTHOG_OPT_OUT'
        client.credentials(**{**client._credentials, header: '1'})
    path, payload, _ = social_actions[event_name]
    assert client.post(path, payload, format='json').status_code == 201
    assert not AnalyticsEvent.objects.exists()


@pytest.mark.parametrize('event_name', EVENTS)
def test_unauthenticated_writes_do_not_emit_events(event_name, social_actions):
    path, payload, _ = social_actions[event_name]
    assert APIClient().post(path, payload, format='json').status_code == 401
    assert not AnalyticsEvent.objects.exists()


@pytest.mark.parametrize('event_name', EVENTS)
def test_rejected_writes_do_not_emit_events(event_name, social_actions, client, bucky):
    path, payload, _ = social_actions[event_name]
    if event_name == 'post_created':
        payload = {'content': ''}
    elif event_name == 'comment_created':
        payload = {**payload, 'post': 999999}
    elif event_name == 'user_followed':
        payload = {'following': bucky.pk}
    else:
        path = '/api/posts/999999/like'
    assert client.post(path, payload, format='json').status_code in {400, 404}
    assert not AnalyticsEvent.objects.exists()


@pytest.mark.parametrize('event_name', ['user_followed', 'post_liked'])
def test_duplicate_requests_do_not_duplicate_events(event_name, social_actions, client):
    path, payload, _ = social_actions[event_name]
    assert client.post(path, payload, format='json').status_code == 201
    assert client.post(path, payload, format='json').status_code == 400
    assert AnalyticsEvent.objects.filter(event=event_name).count() == 1


@pytest.mark.parametrize('event_name', EVENTS)
def test_analytics_failure_does_not_break_social_write(event_name, social_actions, client):
    path, payload, model = social_actions[event_name]
    with patch.object(AnalyticsEvent.objects, 'get_or_create', side_effect=DatabaseError('outbox unavailable')):
        response = client.post(path, payload, format='json')
    assert response.status_code == 201, response.data
    assert model.objects.filter(pk=response.data['id']).exists()
    assert not AnalyticsEvent.objects.exists()


@pytest.mark.parametrize('event_name', EVENTS)
def test_rollback_discards_social_action_and_event(event_name, social_actions, client):
    path, payload, model = social_actions[event_name]
    with pytest.raises(RuntimeError, match='rollback'), transaction.atomic():
        response = client.post(path, payload, format='json')
        assert response.status_code == 201, response.data
        assert AnalyticsEvent.objects.filter(event=event_name).exists()
        raise RuntimeError('rollback')
    assert not model.objects.filter(pk=response.data['id']).exists()
    assert not AnalyticsEvent.objects.exists()


@pytest.mark.parametrize('internal_source', ['staff', 'browser'])
def test_internal_actor_is_marked(internal_source, client, bucky):
    if internal_source == 'staff':
        bucky.is_staff = True
        bucky.save(update_fields=['is_staff'])
    else:
        client.credentials(**{**client._credentials, 'HTTP_X_POSTHOG_INTERNAL_TRAFFIC': '1'})
    assert client.post('/api/posts', {'content': 'An internal test'}, format='json').status_code == 201
    assert AnalyticsEvent.objects.get().properties['internal_traffic'] is True


def test_transfer_and_tip_events_are_distinguishable(client, bucky_tnb_wallet, dmitry):
    transfer = client.post(
        '/api/posts',
        {
            'content': 'A transfer',
            'recipient': dmitry.pk,
            'price_amount': 10,
            'price_currency': bucky_tnb_wallet.currency_id,
        },
        format='json',
    )
    assert transfer.status_code == 201, transfer.data
    event = AnalyticsEvent.objects.get(event='post_created')
    assert event.properties['is_transfer'] is True
    assert 'price_amount' not in event.properties and 'recipient' not in event.properties
    post_id = transfer.data['id']
    assert client.post(f'/api/posts/{post_id}/like').status_code == 201
    assert AnalyticsEvent.objects.get(event='post_liked').properties['is_transfer'] is True
    comment = client.post('/api/comments', {'content': 'A reply', 'post': post_id}, format='json')
    assert comment.status_code == 201, comment.data
    event = AnalyticsEvent.objects.get(event='comment_created')
    assert event.properties['is_transfer'] is True and event.properties['has_tip'] is False

    regular_post = baker.make(Post, owner=dmitry)
    tip = client.post(
        '/api/comments',
        {
            'content': 'A tip',
            'post': regular_post.pk,
            'price_amount': 5,
            'price_currency': bucky_tnb_wallet.currency_id,
        },
        format='json',
    )
    assert tip.status_code == 201, tip.data
    event = AnalyticsEvent.objects.get(event='comment_created', properties__comment_id=tip.data['id'])
    assert event.properties['is_transfer'] is False and event.properties['has_tip'] is True
    assert 'price_amount' not in event.properties and 'price_currency' not in event.properties


def test_edits_reads_and_deletes_do_not_emit_creation_events(social_actions, client):
    post = client.post('/api/posts', {'content': 'Original post'}, format='json').data
    comment = client.post('/api/comments', {'content': 'Original comment', 'post': post['id']}, format='json').data
    assert client.patch(f'/api/posts/{post["id"]}', {'content': 'Edited post'}, format='json').status_code == 200
    assert (
        client.patch(f'/api/comments/{comment["id"]}', {'content': 'Edited comment'}, format='json').status_code == 200
    )
    assert client.get(f'/api/posts/{post["id"]}').status_code == 200
    assert client.get(f'/api/comments/{comment["id"]}').status_code == 200
    assert client.delete(f'/api/comments/{comment["id"]}').status_code == 204
    assert client.delete(f'/api/posts/{post["id"]}').status_code == 204
    assert AnalyticsEvent.objects.filter(event='post_created').count() == 1
    assert AnalyticsEvent.objects.filter(event='comment_created').count() == 1
