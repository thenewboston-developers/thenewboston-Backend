from itertools import count

import pytest
from django.core.cache import cache
from model_bakery import baker

from thenewboston.direct_messages.services import send_message

usernames = count(1)


@pytest.fixture(autouse=True)
def in_memory_channel_layer(settings):
    # Group names contain user ids, which repeat across the databases of parallel test workers that share one Redis
    settings.CHANNEL_LAYERS = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}


@pytest.fixture(autouse=True)
def nobody_online(monkeypatch):
    """Who is connected comes from Redis. Returns the set the tests can add members to."""
    online = set()
    monkeypatch.setattr('thenewboston.direct_messages.views.conversation.online_user_ids', lambda: online)
    return online


@pytest.fixture(autouse=True)
def fresh_throttles():
    # The counts of the send throttle are kept per user id, and ids repeat from one test database to the next
    cache.clear()


@pytest.fixture
def dmitry_api_client(dmitry):
    from rest_framework.test import APIClient

    api_client = APIClient()
    api_client.force_authenticate(dmitry)
    return api_client


@pytest.fixture
def make_member(db):
    def _make_member(**kwargs):
        kwargs.setdefault('username', f'member{next(usernames)}')
        return baker.make('users.User', **kwargs)

    return _make_member


@pytest.fixture
def write():
    """Returns a function with which one member writes to another, and which gives the message."""

    def _write(sender, recipient, content='Hello'):
        message, _, _ = send_message(content=content, recipient=recipient, sender=sender)
        return message

    return _write
