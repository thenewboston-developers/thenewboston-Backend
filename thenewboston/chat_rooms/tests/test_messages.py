from unittest.mock import patch
from uuid import uuid4

import pytest

from thenewboston.chat_rooms.models import RoomMessage
from thenewboston.chat_rooms.throttling import RoomMessageThrottle
from thenewboston.direct_messages.consumers import DirectMessageConsumer

pytestmark = pytest.mark.django_db


def path(room):
    return f'/api/rooms/{room.pk}/messages'


def unread(client, room):
    return next(row['has_unread'] for row in client.get('/api/rooms').data['results'] if row['id'] == room.pk)


def test_message_is_sent_once_as_authenticated_member(authenticated_api_client, bucky, group, outsider, dmitry_client):
    client_id = str(uuid4())
    data = {'client_id': client_id, 'content': ' Hello! ', 'sender': outsider.pk}
    sent = authenticated_api_client.post(path(group), data)
    retry = authenticated_api_client.post(path(group), data)

    assert sent.status_code == 201
    assert retry.status_code == 200
    assert sent.data == retry.data
    assert sent.data['sender']['id'] == bucky.pk
    assert sent.data['sender']['username'] == bucky.username
    assert sent.data['client_id'] == client_id
    assert sent.data['content'] == 'Hello!'
    assert sent.data['edited_date'] is None
    assert dmitry_client.get(path(group)).data == {'has_more': False, 'results': [sent.data]}
    assert not unread(authenticated_api_client, group)
    assert unread(dmitry_client, group)


def test_each_room_pages_backwards_in_reading_order(authenticated_api_client, group, channel, bucky):
    messages = [RoomMessage.objects.create(room=group, sender=bucky, content=str(i)) for i in range(3)]
    RoomMessage.objects.create(room=channel, sender=bucky, content='Different room')

    first = authenticated_api_client.get(path(group), {'limit': 2}).data
    second = authenticated_api_client.get(path(group), {'limit': 2, 'before': messages[1].pk}).data

    assert first['has_more'] is True
    assert [row['content'] for row in first['results']] == ['1', '2']
    assert second['has_more'] is False
    assert [row['content'] for row in second['results']] == ['0']
    assert authenticated_api_client.get(path(group), {'limit': 101}).status_code == 400


def test_only_the_sender_can_edit_and_delete_in_their_own_room(
    authenticated_api_client, group, channel, dmitry_client, outsider_client
):
    created = authenticated_api_client.post(path(group), {'content': 'First'})
    url = f'{path(group)}/{created.data["id"]}'
    assert authenticated_api_client.delete(f'{path(channel)}/{created.data["id"]}').status_code == 404
    assert outsider_client.patch(url, {'content': 'Blocked'}).status_code == 404
    assert outsider_client.delete(url).status_code == 404
    assert dmitry_client.patch(url, {'content': 'Blocked'}).status_code == 403
    assert dmitry_client.delete(url).status_code == 403

    changed = authenticated_api_client.patch(url, {'content': 'Changed'})
    assert changed.data['edited_date']
    assert changed.data['content'] == 'Changed'
    assert dmitry_client.get(path(group)).data['results'] == [changed.data]
    assert unread(dmitry_client, group)
    assert authenticated_api_client.delete(url).status_code == 204
    assert dmitry_client.get(path(group)).data['results'] == []
    assert not unread(dmitry_client, group)


def test_removed_member_cannot_edit_or_read_again(authenticated_api_client, dmitry, dmitry_client, group):
    message = dmitry_client.post(path(group), {'content': 'Here'})
    url = f'{path(group)}/{message.data["id"]}'
    authenticated_api_client.delete(f'/api/rooms/{group.pk}/members/{dmitry.pk}')

    assert dmitry_client.patch(url, {'content': 'Later'}).status_code == 404
    assert dmitry_client.delete(url).status_code == 404
    assert dmitry_client.get(path(group)).status_code == 404
    assert dmitry_client.post(f'/api/rooms/{group.pk}/read', {'message_id': message.data['id']}).status_code == 404


def test_read_cursor_is_per_member_monotonic_and_bounded(authenticated_api_client, group, dmitry_client):
    first, second = [authenticated_api_client.post(path(group), {'content': text}).data for text in ('A', 'B')]
    url = f'/api/rooms/{group.pk}/read'
    assert dmitry_client.post(url, {'message_id': first['id']}).status_code == 204
    assert unread(dmitry_client, group)
    dmitry_client.post(url, {'message_id': second['id'] + 100})
    dmitry_client.post(url, {'message_id': first['id']})
    assert not unread(dmitry_client, group)

    authenticated_api_client.post(path(group), {'content': 'C'})
    assert unread(dmitry_client, group)
    dmitry_client.post(path(group), {'content': 'D'})
    assert not unread(dmitry_client, group)
    assert unread(authenticated_api_client, group)


def test_unjoined_channels_have_no_unread_badge(authenticated_api_client, dmitry_client, channel):
    sent = authenticated_api_client.post(path(channel), {'content': 'Open'})
    url = f'/api/rooms/{channel.pk}'
    assert not dmitry_client.get(url).data['has_unread']
    assert dmitry_client.post(f'{url}/read', {'message_id': sent.data['id']}).status_code == 403
    assert not dmitry_client.post(f'{url}/join').data['has_unread']
    authenticated_api_client.post(path(channel), {'content': 'New'})
    assert unread(dmitry_client, channel)


def test_invalid_or_flooded_writes_are_rejected(authenticated_api_client, group, monkeypatch):
    monkeypatch.setattr(RoomMessageThrottle, 'rate', '4/minute')
    for data in ({'content': ' '}, {'content': 'x' * 4001}, {'content': 'Hi', 'client_id': 'invalid'}):
        assert authenticated_api_client.post(path(group), data).status_code == 400
    assert authenticated_api_client.post(path(group), {'content': 'OK'}).status_code == 201
    assert authenticated_api_client.post(path(group), {'content': 'Flood'}).status_code == 429
    assert group.messages.count() == 1


def test_group_changes_only_invalidate_participants_after_commit(
    authenticated_api_client, bucky, dmitry, group, django_capture_on_commit_callbacks
):
    expected = {'type': 'CHAT_ROOM_CHANGED', 'kind': 'group', 'room_id': group.pk}
    with (
        patch.object(DirectMessageConsumer, 'stream') as private,
        patch.object(DirectMessageConsumer, 'stream_channel_change') as public,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            authenticated_api_client.post(path(group), {'content': 'Private'})
            private.assert_not_called()
        assert {call.args[0]: call.args[1] for call in private.call_args_list} == {
            user_id: expected | {'change': 'message'} for user_id in (bucky.pk, dmitry.pk)
        }
        private.reset_mock()
        with django_capture_on_commit_callbacks(execute=True):
            authenticated_api_client.delete(f'/api/rooms/{group.pk}/members/{dmitry.pk}')
        assert {call.args[0]: call.args[1] for call in private.call_args_list} == {
            user_id: expected | {'change': 'membership'} for user_id in (bucky.pk, dmitry.pk)
        }
        public.assert_not_called()


def test_public_message_invalidates_once_but_read_only_goes_to_reader(
    authenticated_api_client, dmitry, dmitry_client, channel, django_capture_on_commit_callbacks
):
    url = f'/api/rooms/{channel.pk}'
    dmitry_client.post(f'{url}/join')
    with (
        patch.object(DirectMessageConsumer, 'stream') as private,
        patch.object(DirectMessageConsumer, 'stream_channel_change') as public,
        django_capture_on_commit_callbacks(execute=True),
    ):
        data = {'content': 'Hello', 'client_id': str(uuid4())}
        sent = authenticated_api_client.post(path(channel), data)
        authenticated_api_client.post(path(channel), data)
        dmitry_client.post(f'{url}/read', {'message_id': sent.data['id']})
        dmitry_client.post(f'{url}/read', {'message_id': sent.data['id']})
        public.assert_not_called()
    public.assert_called_once_with(channel.pk, 'message', None)
    private.assert_called_once_with(
        dmitry.pk, {'type': 'CHAT_ROOM_CHANGED', 'kind': 'channel', 'room_id': channel.pk, 'change': 'read'}
    )


def test_edits_and_deletions_invalidate_the_affected_message(
    authenticated_api_client, bucky, dmitry, group, channel, django_capture_on_commit_callbacks
):
    for room in (group, channel):
        sent = authenticated_api_client.post(path(room), {'content': 'Original'})
        message_id = sent.data['id']
        url = f'{path(room)}/{message_id}'
        with (
            patch.object(DirectMessageConsumer, 'stream') as private,
            patch.object(DirectMessageConsumer, 'stream_channel_change') as public,
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert authenticated_api_client.patch(url, {'content': 'Updated'}).status_code == 200
            assert authenticated_api_client.delete(url).status_code == 204
        if room == group:
            public.assert_not_called()
            assert private.call_count == 4
            assert {call.args[0] for call in private.call_args_list} == {bucky.pk, dmitry.pk}
            for call in private.call_args_list:
                assert call.args[1] == {
                    'type': 'CHAT_ROOM_CHANGED',
                    'room_id': room.pk,
                    'kind': 'group',
                    'change': 'message',
                    'changed_message_id': message_id,
                }
        else:
            private.assert_not_called()
            assert [call.args for call in public.call_args_list] == [(room.pk, 'message', message_id)] * 2
