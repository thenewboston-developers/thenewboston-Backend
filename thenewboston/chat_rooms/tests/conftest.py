import pytest
from django.core.cache import cache
from model_bakery import baker
from rest_framework.test import APIClient

from thenewboston.chat_rooms.models import Membership, Room


@pytest.fixture(autouse=True)
def fresh_throttles():
    cache.clear()


@pytest.fixture
def dmitry_client(dmitry):
    client = APIClient()
    client.force_authenticate(dmitry)
    return client


@pytest.fixture
def outsider(db):
    return baker.make('users.User', username='outsider')


@pytest.fixture
def outsider_client(outsider):
    client = APIClient()
    client.force_authenticate(outsider)
    return client


@pytest.fixture
def group(bucky, dmitry):
    room = Room.objects.create(name='Team', kind=Room.Kind.GROUP, owner=bucky)
    Membership.objects.create(room=room, user=bucky)
    Membership.objects.create(room=room, user=dmitry)
    return room


@pytest.fixture
def channel(bucky):
    room = Room.objects.create(name='city', kind=Room.Kind.CHANNEL, owner=bucky)
    Membership.objects.create(room=room, user=bucky)
    return room
