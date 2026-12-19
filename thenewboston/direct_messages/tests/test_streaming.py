import json
import logging
from unittest.mock import patch

import pytest
from django.core.serializers.json import DjangoJSONEncoder

from thenewboston.direct_messages.consumers import DirectMessageConsumer
from thenewboston.direct_messages.models import DirectMessage


@pytest.fixture
def streamed(django_capture_on_commit_callbacks):
    """
    Returns a function that makes a request and gives its response with what went out on commit, as a dictionary of
    the message each member received.
    """

    def _streamed(request):
        with patch.object(DirectMessageConsumer, 'stream') as stream, django_capture_on_commit_callbacks(execute=True):
            response = request()
            stream.assert_not_called()
        user_ids = [call.args[0] for call in stream.call_args_list]
        messages = {call.args[0]: call.args[1] for call in stream.call_args_list}
        # Nobody is told twice
        assert len(user_ids) == len(messages)
        # What cannot be encoded would only fail once it reaches the channel layer
        json.dumps(messages, cls=DjangoJSONEncoder)
        return response, messages

    return _streamed


@pytest.mark.django_db
def test_new_message_is_sent_to_both_members_as_each_sees_the_conversation(
    authenticated_api_client, bucky, dmitry, make_member, streamed, write
):
    write(make_member(), dmitry)

    response, messages = streamed(
        lambda: authenticated_api_client.post(f'/api/conversations/{dmitry.pk}/messages', {'content': 'Hello'})
    )

    assert set(messages) == {bucky.pk, dmitry.pk}
    for_sender, for_recipient = messages[bucky.pk], messages[dmitry.pk]
    assert for_sender['type'] == for_recipient['type'] == 'create.direct_message'
    assert for_sender['message'] == for_recipient['message'] == response.data['message']
    assert for_sender['conversation'] == response.data['conversation']
    assert for_sender['conversation']['user']['id'] == dmitry.pk
    assert for_sender['conversation']['unread_count'] == 0
    assert for_sender['total_unread_count'] == 0
    assert for_recipient['conversation']['id'] == for_sender['conversation']['id']
    assert for_recipient['conversation']['user']['id'] == bucky.pk
    assert for_recipient['conversation']['user']['username'] == 'bucky'
    assert for_recipient['conversation']['unread_count'] == 1
    assert for_recipient['conversation']['last_message'] == response.data['message']
    # With what was unread in the other conversation
    assert for_recipient['total_unread_count'] == 2
    # A message does not tell who is connected
    assert 'is_online' not in for_recipient['conversation']['user']


@pytest.mark.django_db
def test_repeated_message_is_not_sent_again(authenticated_api_client, dmitry, streamed):
    data = {'client_id': '2c1f9c0e-5a53-4b7a-9c0c-0d8b6e0d7a11', 'content': 'Hello'}
    url = f'/api/conversations/{dmitry.pk}/messages'

    _, first = streamed(lambda: authenticated_api_client.post(url, data))
    response, second = streamed(lambda: authenticated_api_client.post(url, data))

    assert len(first) == 2
    assert response.status_code == 200
    assert second == {}


@pytest.mark.django_db
def test_refused_message_is_not_sent(authenticated_api_client, dmitry, streamed):
    url = f'/api/conversations/{dmitry.pk}/messages'

    _, invalid = streamed(lambda: authenticated_api_client.post(url, {'content': ''}))
    authenticated_api_client.post(f'/api/conversations/{dmitry.pk}/block')
    _, blocked = streamed(lambda: authenticated_api_client.post(url, {'content': 'Hello'}))

    assert invalid == blocked == {}


@pytest.mark.django_db
def test_edited_message_is_sent_to_both_members(authenticated_api_client, bucky, dmitry, streamed, write):
    write(bucky, dmitry, 'First')
    latest = write(bucky, dmitry, 'Secnd')
    url = f'/api/conversations/{dmitry.pk}/messages/{latest.pk}'

    response, messages = streamed(lambda: authenticated_api_client.patch(url, {'content': 'Second'}))
    _, unchanged = streamed(lambda: authenticated_api_client.patch(url, {'content': 'Second'}))

    assert set(messages) == {bucky.pk, dmitry.pk}
    for message in messages.values():
        assert message['type'] == 'update.direct_message'
        assert message['message'] == response.data
        # The inbox shows the new text
        assert message['conversation']['last_message']['content'] == 'Second'
    assert messages[dmitry.pk]['conversation']['unread_count'] == 2
    assert unchanged == {}


@pytest.mark.django_db
def test_edit_of_an_older_message_leaves_the_latest_one_in_the_inbox(
    authenticated_api_client, bucky, dmitry, streamed, write
):
    first = write(bucky, dmitry, 'Frst')
    write(bucky, dmitry, 'Second')

    _, messages = streamed(
        lambda: authenticated_api_client.patch(
            f'/api/conversations/{dmitry.pk}/messages/{first.pk}', {'content': 'First'}
        )
    )

    assert messages[dmitry.pk]['message']['content'] == 'First'
    assert messages[dmitry.pk]['conversation']['last_message']['content'] == 'Second'


@pytest.mark.django_db
def test_deleted_message_is_sent_to_both_members(authenticated_api_client, bucky, dmitry, streamed, write):
    first = write(bucky, dmitry, 'First')
    latest = write(bucky, dmitry, 'Second')

    _, messages = streamed(
        lambda: authenticated_api_client.delete(f'/api/conversations/{dmitry.pk}/messages/{latest.pk}')
    )

    assert set(messages) == {bucky.pk, dmitry.pk}
    for message in messages.values():
        assert message['type'] == 'delete.direct_message'
        assert message['message_id'] == latest.pk
        assert message['conversation']['last_message']['id'] == first.pk
    assert messages[dmitry.pk]['conversation']['unread_count'] == 1
    assert messages[dmitry.pk]['total_unread_count'] == 1


@pytest.mark.django_db
def test_reading_is_sent_to_both_members_once(authenticated_api_client, bucky, dmitry, streamed, write):
    latest = write(dmitry, bucky)
    url = f'/api/conversations/{dmitry.pk}/read'

    _, messages = streamed(lambda: authenticated_api_client.post(url))
    _, again = streamed(lambda: authenticated_api_client.post(url))

    assert set(messages) == {bucky.pk, dmitry.pk}
    # The other pages of the reader drop their badge, the writer sees that the message was seen
    assert messages[bucky.pk]['type'] == messages[dmitry.pk]['type'] == 'update.conversation'
    assert messages[bucky.pk]['conversation']['unread_count'] == 0
    assert messages[bucky.pk]['total_unread_count'] == 0
    assert messages[dmitry.pk]['conversation']['user_last_read_message_id'] == latest.pk
    assert again == {}


@pytest.mark.django_db
def test_block_is_sent_to_both_members(authenticated_api_client, bucky, dmitry, streamed):
    url = f'/api/conversations/{dmitry.pk}/block'

    _, blocked = streamed(lambda: authenticated_api_client.post(url))
    _, blocked_again = streamed(lambda: authenticated_api_client.post(url))
    _, unblocked = streamed(lambda: authenticated_api_client.delete(url))
    _, unblocked_again = streamed(lambda: authenticated_api_client.delete(url))

    assert blocked[bucky.pk]['type'] == blocked[dmitry.pk]['type'] == 'update.conversation'
    assert blocked[bucky.pk]['conversation']['is_blocked_by_me'] is True
    assert blocked[bucky.pk]['conversation']['user']['id'] == dmitry.pk
    assert blocked[dmitry.pk]['conversation']['is_blocked_by_user'] is True
    assert blocked[dmitry.pk]['conversation']['user']['id'] == bucky.pk
    # The two have not written yet: the member it is with is what names the conversation
    assert blocked[dmitry.pk]['conversation']['id'] is None
    assert unblocked[dmitry.pk]['conversation']['is_blocked_by_user'] is False
    assert blocked_again == unblocked_again == {}


@pytest.mark.django_db
def test_failure_to_send_does_not_undo_the_message(
    authenticated_api_client, bucky, dmitry, caplog, django_capture_on_commit_callbacks
):
    caplog.set_level(logging.ERROR, logger='thenewboston.direct_messages.streaming')

    def stream(user_id, message):
        if user_id == min(bucky.pk, dmitry.pk):
            raise RuntimeError('Redis is down')
        delivered.append(user_id)

    delivered = []
    with (
        patch.object(DirectMessageConsumer, 'stream', side_effect=stream),
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = authenticated_api_client.post(f'/api/conversations/{dmitry.pk}/messages', {'content': 'Hello'})

    assert response.status_code == 201
    assert DirectMessage.objects.count() == 1
    # The member after the one that could not be told is told all the same
    assert delivered == [max(bucky.pk, dmitry.pk)]
    assert [record.getMessage() for record in caplog.records] == [
        f'Unable to stream a direct message event to user {min(bucky.pk, dmitry.pk)}'
    ]
    # The text of a message stays out of the logs
    assert 'Hello' not in caplog.text


@pytest.mark.django_db
def test_saved_messages_are_sent_only_to_the_owner_without_changing_unread_counts(
    authenticated_api_client, bucky, dmitry, streamed, write
):
    write(dmitry, bucky)
    url = f'/api/conversations/{bucky.pk}/messages'

    response, messages = streamed(lambda: authenticated_api_client.post(url, {'content': 'A note'}))

    assert set(messages) == {bucky.pk}
    assert messages[bucky.pk]['message'] == response.data['message']
    assert messages[bucky.pk]['conversation']['unread_count'] == 0
    assert messages[bucky.pk]['total_unread_count'] == 1
