import json
import logging

import pytest
import pytest_asyncio
from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from rest_framework.test import APIClient

from thenewboston.authentication.serializers.token import TokenSerializer
from thenewboston.authentication.websocket import ACCESS_TOKEN_SUBPROTOCOL
from thenewboston.direct_messages.consumers import DirectMessageConsumer, direct_message
from thenewboston.direct_messages.models import DirectMessageBlock
from thenewboston.direct_messages.services import send_message
from thenewboston.general.consumers import authenticated_user
from thenewboston.project.asgi import application

pytestmark = pytest.mark.asyncio

# The token check and the consumer read the database on connections of their own, so they find only what is committed
committed = pytest.mark.django_db(transaction=True)


def offer(user):
    return [ACCESS_TOKEN_SUBPROTOCOL, TokenSerializer.get_access_token(user)]


def path(user):
    return f'/ws/direct-messages/{user.pk}'


def typing(user):
    return json.dumps({'type': 'typing', 'user': user.pk})


@sync_to_async
def write(sender, recipient):
    send_message(content='Hello', recipient=recipient, sender=sender)


@pytest.fixture
def authentication_log(caplog):
    caplog.set_level(logging.INFO, logger=authenticated_user.__name__)
    return lambda: [record.getMessage() for record in caplog.records if record.name == authenticated_user.__name__]


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 1000.0

    monkeypatch.setattr(direct_message, 'monotonic', lambda: Clock.now)
    return Clock


@pytest_asyncio.fixture
async def connect():
    communicators = []

    async def _connect(path, subprotocols=None):
        communicator = WebsocketCommunicator(application, path, subprotocols=subprotocols)
        communicators.append(communicator)
        is_connected, subprotocol_or_close_code = await communicator.connect()
        return communicator, is_connected, subprotocol_or_close_code

    yield _connect

    for communicator in communicators:
        await communicator.disconnect()


@committed
async def test_member_receives_the_events_of_their_conversations(connect, authentication_log, bucky, dmitry):
    communicator, is_connected, subprotocol = await connect(path(bucky), offer(bucky))
    other, _, _ = await connect(path(dmitry), offer(dmitry))

    assert is_connected
    # A browser fails the connection unless one of the subprotocols it offered is selected
    assert subprotocol == ACCESS_TOKEN_SUBPROTOCOL

    await sync_to_async(DirectMessageConsumer.stream)(bucky.pk, {'type': 'create.direct_message', 'message': {'id': 1}})

    assert await communicator.receive_json_from() == {'type': 'create.direct_message', 'message': {'id': 1}}
    assert await other.receive_nothing()
    assert authentication_log() == []


async def test_connection_without_token_is_rejected(connect, authentication_log, bucky):
    communicator, is_connected, _ = await connect(path(bucky))

    assert not is_connected
    assert not get_channel_layer().groups
    assert authentication_log() == [f'Rejected websocket connection to {path(bucky)!r}: no access token']


@committed
async def test_connection_with_token_of_another_member_is_rejected(connect, authentication_log, bucky, dmitry):
    communicator, is_connected, _ = await connect(path(bucky), offer(dmitry))

    assert not is_connected
    assert not get_channel_layer().groups
    assert authentication_log() == [
        f'Rejected websocket connection to {path(bucky)!r}: access token belongs to user {dmitry.pk}'
    ]


@committed
@pytest.mark.parametrize('with_token_of_another_member', (False, True))
async def test_connection_that_is_not_proven_stays_silent_when_enforcement_is_off(
    connect, bucky, dmitry, settings, with_token_of_another_member
):
    # The other user streams hand their events to such a connection in this mode. Private messages are never handed out.
    settings.ENFORCE_WEBSOCKET_AUTHENTICATION = False
    await write(dmitry, bucky)

    communicator, is_connected, _ = await connect(path(bucky), offer(dmitry) if with_token_of_another_member else None)

    assert is_connected
    assert not get_channel_layer().groups

    await sync_to_async(DirectMessageConsumer.stream)(bucky.pk, {'type': 'create.direct_message'})
    await communicator.send_to(text_data=typing(dmitry))

    assert await communicator.receive_nothing()


@committed
async def test_message_reaches_the_pages_of_both_members(connect, bucky, dmitry):
    for_bucky, _, _ = await connect(path(bucky), offer(bucky))
    for_dmitry, _, _ = await connect(path(dmitry), offer(dmitry))
    api_client = APIClient()
    api_client.force_authenticate(bucky)

    response = await sync_to_async(api_client.post)(f'/api/conversations/{dmitry.pk}/messages', {'content': 'Hello'})

    assert response.status_code == 201
    sent = await for_bucky.receive_json_from()
    received = await for_dmitry.receive_json_from()
    assert sent['type'] == received['type'] == 'create.direct_message'
    assert sent['message'] == received['message'] == json.loads(json.dumps(response.data['message']))
    assert sent['conversation']['user']['username'] == 'dmitry'
    assert sent['total_unread_count'] == 0
    assert received['conversation']['user']['username'] == 'bucky'
    assert received['conversation']['unread_count'] == received['total_unread_count'] == 1


@committed
async def test_typing_is_told_to_the_other_member(connect, bucky, dmitry, clock):
    await write(dmitry, bucky)
    for_bucky, _, _ = await connect(path(bucky), offer(bucky))
    for_dmitry, _, _ = await connect(path(dmitry), offer(dmitry))

    await for_bucky.send_to(text_data=typing(dmitry))

    assert await for_dmitry.receive_json_from() == {'type': 'update.direct_message_typing', 'user_id': bucky.pk}
    assert await for_bucky.receive_nothing()


@committed
async def test_typing_is_told_once_per_interval(connect, bucky, dmitry, clock):
    await write(dmitry, bucky)
    for_bucky, _, _ = await connect(path(bucky), offer(bucky))
    for_dmitry, _, _ = await connect(path(dmitry), offer(dmitry))

    for _ in range(3):
        await for_bucky.send_to(text_data=typing(dmitry))

    assert (await for_dmitry.receive_json_from())['user_id'] == bucky.pk
    assert await for_dmitry.receive_nothing()

    clock.now += direct_message.TYPING_INTERVAL_SECONDS
    await for_bucky.send_to(text_data=typing(dmitry))

    assert (await for_dmitry.receive_json_from())['user_id'] == bucky.pk


@committed
async def test_typing_is_not_told_to_a_member_one_has_no_conversation_with(connect, bucky, dmitry, clock):
    for_bucky, _, _ = await connect(path(bucky), offer(bucky))
    for_dmitry, _, _ = await connect(path(dmitry), offer(dmitry))

    await for_bucky.send_to(text_data=typing(dmitry))

    assert await for_dmitry.receive_nothing()

    # Once they write, it is: what a connection knows about a member is not kept for long
    await write(bucky, dmitry)
    clock.now += direct_message.REACHABILITY_SECONDS
    await for_bucky.send_to(text_data=typing(dmitry))

    assert (await for_dmitry.receive_json_from())['user_id'] == bucky.pk


@committed
@pytest.mark.parametrize('blocker', ('bucky', 'dmitry'))
async def test_typing_is_not_told_across_a_block(connect, bucky, dmitry, clock, blocker):
    await write(dmitry, bucky)
    blocker, blocked = (bucky, dmitry) if blocker == 'bucky' else (dmitry, bucky)
    await sync_to_async(DirectMessageBlock.objects.create)(blocker=blocker, blocked=blocked)
    for_bucky, _, _ = await connect(path(bucky), offer(bucky))
    for_dmitry, _, _ = await connect(path(dmitry), offer(dmitry))

    await for_bucky.send_to(text_data=typing(dmitry))

    assert await for_dmitry.receive_nothing()


@committed
async def test_what_is_not_understood_is_ignored(connect, bucky, dmitry, clock):
    await write(dmitry, bucky)
    for_bucky, _, _ = await connect(path(bucky), offer(bucky))
    for_dmitry, _, _ = await connect(path(dmitry), offer(dmitry))

    for text_data in (
        'not json',
        '[]',
        '"typing"',
        json.dumps({'type': 'typing'}),
        json.dumps({'type': 'typing', 'user': str(dmitry.pk)}),
        json.dumps({'type': 'typing', 'user': True}),
        json.dumps({'type': 'typing', 'user': -1}),
        json.dumps({'type': 'typing', 'user': 2**63}),
        json.dumps({'type': 'typing', 'user': bucky.pk}),
        json.dumps({'type': 'create.direct_message', 'user': dmitry.pk}),
        json.dumps({'type': 'typing', 'user': dmitry.pk, 'padding': 'x' * direct_message.MAX_RECEIVED_LENGTH}),
    ):
        await for_bucky.send_to(text_data=text_data)
    await for_bucky.send_to(bytes_data=b'typing')

    assert await for_dmitry.receive_nothing()
    assert await for_bucky.receive_nothing()

    # The connection is still there and still works
    await for_bucky.send_to(text_data=typing(dmitry))

    assert (await for_dmitry.receive_json_from())['user_id'] == bucky.pk


@committed
async def test_connection_remembers_a_bounded_number_of_members(connect, bucky, dmitry, clock, monkeypatch):
    monkeypatch.setattr(direct_message, 'MAX_REMEMBERED_MEMBERS', 3)
    await write(dmitry, bucky)
    for_bucky, _, _ = await connect(path(bucky), offer(bucky))
    for_dmitry, _, _ = await connect(path(dmitry), offer(dmitry))

    for user_id in range(10_000, 10_010):
        await for_bucky.send_to(text_data=json.dumps({'type': 'typing', 'user': user_id}))
    await for_bucky.send_to(text_data=typing(dmitry))

    assert (await for_dmitry.receive_json_from())['user_id'] == bucky.pk


@committed
async def test_only_verified_connections_receive_public_channel_changes(connect, bucky, dmitry, settings):
    settings.ENFORCE_WEBSOCKET_AUTHENTICATION = False
    for_bucky, _, _ = await connect(path(bucky), offer(bucky))
    for_dmitry, _, _ = await connect(path(dmitry), offer(dmitry))
    unverified, _, _ = await connect(path(bucky))

    await sync_to_async(DirectMessageConsumer.stream_channel_change)(34, 'message')

    expected = {'type': 'CHAT_ROOM_CHANGED', 'room_id': 34, 'kind': 'channel', 'change': 'message'}
    assert await for_bucky.receive_json_from() == expected
    assert await for_dmitry.receive_json_from() == expected
    await sync_to_async(DirectMessageConsumer.stream_channel_change)(34, 'message', 123)
    assert await for_bucky.receive_json_from() == expected | {'changed_message_id': 123}
    assert await for_dmitry.receive_json_from() == expected | {'changed_message_id': 123}
    assert await unverified.receive_nothing()
    await for_bucky.disconnect()
    await for_dmitry.disconnect()
    assert not get_channel_layer().groups


def typing_in_home_channel():
    return json.dumps({'type': 'typing', 'channel': 'general'})


@committed
async def test_typing_in_the_home_channel_is_told_to_everyone_who_has_it_open(connect, bucky, dmitry, clock):
    for_bucky, _, _ = await connect(path(bucky), offer(bucky))
    for_dmitry, _, _ = await connect(path(dmitry), offer(dmitry))
    visitor, _, _ = await connect('/ws/feed')

    await for_bucky.send_to(text_data=typing_in_home_channel())

    # Anyone can read the home channel, so who writes there is no secret either
    assert await visitor.receive_json_from() == {
        'type': 'update.feed_typing',
        'user': {'id': bucky.pk, 'username': 'bucky'},
    }
    assert await for_bucky.receive_nothing()
    assert await for_dmitry.receive_nothing()


@committed
async def test_typing_in_the_home_channel_is_told_once_per_interval(connect, bucky, dmitry, clock):
    await write(dmitry, bucky)
    for_bucky, _, _ = await connect(path(bucky), offer(bucky))
    for_dmitry, _, _ = await connect(path(dmitry), offer(dmitry))
    visitor, _, _ = await connect('/ws/feed')

    for _ in range(3):
        await for_bucky.send_to(text_data=typing_in_home_channel())

    assert (await visitor.receive_json_from())['user']['id'] == bucky.pk
    assert await visitor.receive_nothing()

    # Its pace is its own: typing to a member in between is told as well
    await for_bucky.send_to(text_data=typing(dmitry))
    assert (await for_dmitry.receive_json_from())['user_id'] == bucky.pk

    clock.now += direct_message.TYPING_INTERVAL_SECONDS
    await for_bucky.send_to(text_data=typing_in_home_channel())

    assert (await visitor.receive_json_from())['user']['id'] == bucky.pk


@committed
async def test_typing_in_another_channel_is_not_told(connect, bucky, clock):
    for_bucky, _, _ = await connect(path(bucky), offer(bucky))
    visitor, _, _ = await connect('/ws/feed')

    for channel in ('poker', '', None, 7, ['general']):
        await for_bucky.send_to(text_data=json.dumps({'type': 'typing', 'channel': channel}))

    assert await visitor.receive_nothing()


@committed
async def test_connection_that_is_not_proven_cannot_report_typing_in_the_home_channel(connect, bucky, settings):
    settings.ENFORCE_WEBSOCKET_AUTHENTICATION = False
    unverified, is_connected, _ = await connect(path(bucky))
    visitor, _, _ = await connect('/ws/feed')

    assert is_connected
    await unverified.send_to(text_data=typing_in_home_channel())

    assert await visitor.receive_nothing()
