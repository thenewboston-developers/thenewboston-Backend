from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from model_bakery import baker

from thenewboston.direct_messages import constants
from thenewboston.direct_messages.models import Conversation, DirectMessage
from thenewboston.direct_messages.throttling import DirectMessageSendThrottle


def url(user):
    return f'/api/conversations/{user.pk}/messages'


@pytest.mark.django_db
def test_conversation_can_be_read_before_it_begins(authenticated_api_client, dmitry, nobody_online):
    nobody_online.add(dmitry.pk)

    response = authenticated_api_client.get(url(dmitry))

    assert response.status_code == 200
    assert response.data == {
        'conversation': {
            'created_date': None,
            'id': None,
            'is_blocked_by_me': False,
            'is_blocked_by_user': False,
            'last_message': None,
            'last_read_message_id': 0,
            'unread_count': 0,
            'user': {
                'avatar': None,
                'avatar_thumbnail': None,
                'id': dmitry.pk,
                'is_online': True,
                'username': 'dmitry',
            },
            'user_last_read_message_id': 0,
        },
        'has_more': False,
        'results': [],
    }
    assert not Conversation.objects.exists()


@pytest.mark.django_db
def test_first_message_begins_the_conversation(authenticated_api_client, bucky, dmitry):
    response = authenticated_api_client.post(url(dmitry), {'content': 'Hello Dmitry'})

    assert response.status_code == 201
    conversation = Conversation.objects.get()
    message = DirectMessage.objects.get()
    assert (conversation.user_one_id, conversation.user_two_id) == tuple(sorted((bucky.pk, dmitry.pk)))
    assert conversation.initiator == bucky
    assert conversation.last_message == message
    assert conversation.last_message_date == message.created_date
    assert response.data['message'] == {
        'client_id': None,
        'content': 'Hello Dmitry',
        'conversation': conversation.pk,
        'created_date': response.data['message']['created_date'],
        'edited_date': None,
        'id': message.pk,
        'price_amount': None,
        'price_currency': None,
        'sender': bucky.pk,
    }
    assert response.data['conversation']['id'] == conversation.pk
    assert response.data['conversation']['last_message'] == response.data['message']
    assert response.data['conversation']['user']['id'] == dmitry.pk
    # A message alone does not tell who is connected
    assert 'is_online' not in response.data['conversation']['user']
    # The sender has read what they wrote, the recipient has not
    assert conversation.get_last_read_message_id(bucky.pk) == message.pk
    assert conversation.get_unread_count(bucky.pk) == 0
    assert conversation.get_last_read_message_id(dmitry.pk) == 0
    assert conversation.get_unread_count(dmitry.pk) == 1


@pytest.mark.django_db
def test_both_members_write_in_the_same_conversation(authenticated_api_client, dmitry_api_client, bucky, dmitry):
    authenticated_api_client.post(url(dmitry), {'content': 'Hello'})
    authenticated_api_client.post(url(dmitry), {'content': 'Are you there?'})
    answer = dmitry_api_client.post(url(bucky), {'content': 'I am'})

    assert answer.status_code == 201
    conversation = Conversation.objects.get()
    assert conversation.initiator == bucky
    assert conversation.messages.count() == 3
    # Answering reads what came before
    assert conversation.get_unread_count(dmitry.pk) == 0
    assert conversation.get_last_read_message_id(dmitry.pk) == answer.data['message']['id']
    assert conversation.get_unread_count(bucky.pk) == 1

    response = authenticated_api_client.get(url(dmitry))

    assert [message['content'] for message in response.data['results']] == ['Hello', 'Are you there?', 'I am']
    assert response.data['conversation']['unread_count'] == 1
    assert response.data['conversation']['user_last_read_message_id'] == answer.data['message']['id']


@pytest.mark.django_db
def test_messages_are_read_in_pages_from_the_latest_back(authenticated_api_client, bucky, dmitry, write):
    messages = [write(dmitry, bucky, f'Message {number}') for number in range(1, 6)]

    latest = authenticated_api_client.get(url(dmitry), {'limit': 2})
    older = authenticated_api_client.get(url(dmitry), {'before': messages[3].pk, 'limit': 2})
    oldest = authenticated_api_client.get(url(dmitry), {'before': messages[1].pk, 'limit': 2})

    assert [message['content'] for message in latest.data['results']] == ['Message 4', 'Message 5']
    assert latest.data['has_more'] is True
    assert [message['content'] for message in older.data['results']] == ['Message 2', 'Message 3']
    assert older.data['has_more'] is True
    assert [message['content'] for message in oldest.data['results']] == ['Message 1']
    assert oldest.data['has_more'] is False


@pytest.mark.django_db
@pytest.mark.parametrize('params', ({'limit': 0}, {'limit': 101}, {'limit': 'many'}, {'before': 0}, {'before': 2**63}))
def test_page_of_messages_must_make_sense(authenticated_api_client, dmitry, params):
    response = authenticated_api_client.get(url(dmitry), params)

    assert response.status_code == 400


@pytest.mark.django_db
def test_reading_does_not_mark_messages_as_read(authenticated_api_client, bucky, dmitry, write):
    write(dmitry, bucky)

    response = authenticated_api_client.get(url(dmitry))

    assert response.data['conversation']['unread_count'] == 1
    assert Conversation.objects.get().get_unread_count(bucky.pk) == 1


@pytest.mark.django_db
def test_members_cannot_read_the_conversations_of_others(authenticated_api_client, dmitry, make_member, write):
    zoe = make_member()
    write(dmitry, zoe, 'Not for Bucky')

    for other in (dmitry, zoe):
        response = authenticated_api_client.get(url(other))

        assert response.data['conversation']['id'] is None
        assert response.data['results'] == []


@pytest.mark.django_db
@pytest.mark.parametrize('method', ('get', 'post'))
def test_there_is_no_conversation_with_a_missing_user(authenticated_api_client, bucky, method):
    for user_id in (bucky.pk + 1000, 2**63, 2**80):
        response = getattr(authenticated_api_client, method)(
            f'/api/conversations/{user_id}/messages', {'content': 'Hello'}
        )

        assert response.status_code == 404
    assert not Conversation.objects.exists()


@pytest.mark.django_db
def test_deactivated_member_can_be_read_but_not_written_to(authenticated_api_client, bucky, dmitry, write):
    write(dmitry, bucky, 'Before leaving')
    dmitry.is_active = False
    dmitry.save()

    assert authenticated_api_client.get(url(dmitry)).data['results'][0]['content'] == 'Before leaving'
    assert authenticated_api_client.post(url(dmitry), {'content': 'Still there?'}).status_code == 404
    assert DirectMessage.objects.count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    'data',
    (
        {},
        {'content': ''},
        {'content': '   '},
        {'content': None},
        {'content': 'x' * (constants.MESSAGE_MAX_LENGTH + 1)},
        {'content': 'Hello', 'client_id': 'not-a-uuid'},
    ),
)
def test_message_must_have_valid_content(authenticated_api_client, dmitry, data):
    response = authenticated_api_client.post(url(dmitry), data)

    assert response.status_code == 400
    assert not Conversation.objects.exists()


@pytest.mark.django_db
def test_message_keeps_its_line_breaks_and_loses_the_space_around_it(authenticated_api_client, dmitry):
    response = authenticated_api_client.post(url(dmitry), {'content': '  First line\nSecond line \n'})

    assert response.data['message']['content'] == 'First line\nSecond line'


@pytest.mark.django_db
def test_longest_message_is_accepted(authenticated_api_client, dmitry):
    response = authenticated_api_client.post(url(dmitry), {'content': 'x' * constants.MESSAGE_MAX_LENGTH})

    assert response.status_code == 201


@pytest.mark.django_db
def test_message_sent_twice_is_stored_once(authenticated_api_client, bucky, dmitry):
    data = {'client_id': str(uuid4()), 'content': 'Hello'}

    first = authenticated_api_client.post(url(dmitry), data)
    second = authenticated_api_client.post(url(dmitry), data)

    assert first.status_code == 201
    assert first.data['message']['client_id'] == data['client_id']
    assert second.status_code == 200
    assert second.data['message'] == first.data['message']
    assert DirectMessage.objects.count() == 1
    assert Conversation.objects.get().get_unread_count(dmitry.pk) == 1


@pytest.mark.django_db
def test_the_same_client_id_cannot_be_used_in_two_conversations(authenticated_api_client, dmitry, make_member):
    data = {'client_id': str(uuid4()), 'content': 'Hello'}
    authenticated_api_client.post(url(dmitry), data)

    response = authenticated_api_client.post(url(make_member()), data)

    assert response.status_code == 400
    assert DirectMessage.objects.count() == 1
    # Not even the conversation it would have begun is kept
    assert Conversation.objects.count() == 1


@pytest.mark.django_db
def test_two_members_can_use_the_same_client_id(authenticated_api_client, dmitry_api_client, bucky, dmitry):
    data = {'client_id': str(uuid4()), 'content': 'Hello'}

    assert authenticated_api_client.post(url(dmitry), data).status_code == 201
    assert dmitry_api_client.post(url(bucky), data).status_code == 201
    assert DirectMessage.objects.count() == 2


@pytest.mark.django_db
def test_messages_are_limited_per_minute(authenticated_api_client, dmitry, monkeypatch):
    monkeypatch.setattr(DirectMessageSendThrottle, 'rate', '2/minute')

    statuses = [authenticated_api_client.post(url(dmitry), {'content': 'Hello'}).status_code for _ in range(3)]

    assert statuses == [201, 201, 429]
    assert DirectMessage.objects.count() == 2
    # Reading is not what the limit is for
    assert authenticated_api_client.get(url(dmitry)).status_code == 200


@pytest.mark.django_db
def test_new_conversations_are_limited_per_day(authenticated_api_client, bucky, dmitry, make_member, monkeypatch):
    monkeypatch.setattr('thenewboston.direct_messages.services.NEW_CONVERSATION_LIMIT', 2)
    first, second, third = make_member(), make_member(), make_member()
    # Being written to does not count, and neither does what was begun before today
    authenticated_api_client.post(url(first), {'content': 'Hello'})
    authenticated_api_client.post(url(second), {'content': 'Hello'})
    baker.make(DirectMessage, conversation=Conversation.objects.first(), sender=first)

    refused = authenticated_api_client.post(url(third), {'content': 'Hello'})

    assert refused.status_code == 429
    assert 'new conversations' in refused.data['message']
    assert Conversation.objects.count() == 2
    # The conversations that exist go on
    assert authenticated_api_client.post(url(first), {'content': 'Hello again'}).status_code == 201

    Conversation.objects.filter(user_one__in=(bucky, first), user_two__in=(bucky, first)).update(
        created_date=timezone.now() - timedelta(days=1, minutes=1)
    )

    assert authenticated_api_client.post(url(third), {'content': 'Hello'}).status_code == 201


@pytest.mark.django_db
def test_answering_does_not_count_as_a_new_conversation(
    authenticated_api_client, bucky, make_member, monkeypatch, write
):
    monkeypatch.setattr('thenewboston.direct_messages.services.NEW_CONVERSATION_LIMIT', 1)
    first, second = make_member(), make_member()
    write(first, bucky)
    write(second, bucky)

    assert authenticated_api_client.post(url(first), {'content': 'Hello'}).status_code == 201
    assert authenticated_api_client.post(url(second), {'content': 'Hello'}).status_code == 201


@pytest.mark.django_db
def test_saved_messages_use_a_single_private_conversation(authenticated_api_client, bucky, dmitry_api_client):
    path = url(bucky)
    empty = authenticated_api_client.get(path)
    assert empty.data['conversation']['user']['id'] == bucky.pk
    assert empty.data['results'] == []
    assert not Conversation.objects.exists()

    data = {'client_id': str(uuid4()), 'content': 'Remember this'}
    first = authenticated_api_client.post(path, data)
    retry = authenticated_api_client.post(path, data)
    second = authenticated_api_client.post(path, {'content': 'Another note'})

    assert first.status_code == second.status_code == 201
    assert retry.status_code == 200
    assert retry.data['message'] == first.data['message']
    conversation = Conversation.objects.get()
    assert conversation.user_one == conversation.user_two == bucky
    assert authenticated_api_client.get(path).data['results'] == [first.data['message'], second.data['message']]
    inbox = authenticated_api_client.get('/api/conversations').data
    assert inbox['count'] == 1
    assert inbox['results'][0]['last_message'] == second.data['message']
    assert inbox['results'][0]['last_read_message_id'] == second.data['message']['id']
    assert inbox['results'][0]['unread_count'] == inbox['unread_count'] == 0
    assert authenticated_api_client.post(f'/api/conversations/{bucky.pk}/read').data['unread_count'] == 0

    note = f'{path}/{second.data["message"]["id"]}'
    assert dmitry_api_client.get('/api/conversations').data['count'] == 0
    assert dmitry_api_client.get(path).data['results'] == []
    assert dmitry_api_client.patch(note, {'content': 'Changed'}).status_code == 404
    assert dmitry_api_client.delete(note).status_code == 404

    assert authenticated_api_client.patch(note, {'content': 'Changed'}).data['content'] == 'Changed'
    assert authenticated_api_client.delete(note).status_code == 204
    assert authenticated_api_client.get(path).data['results'] == [first.data['message']]
    assert authenticated_api_client.get('/api/conversations/unread-count').data['unread_count'] == 0


@pytest.mark.django_db
def test_saved_messages_do_not_consume_or_require_new_conversation_quota(
    authenticated_api_client, bucky, dmitry, monkeypatch
):
    monkeypatch.setattr('thenewboston.direct_messages.services.NEW_CONVERSATION_LIMIT', 0)
    assert authenticated_api_client.post(url(bucky), {'content': 'A note'}).status_code == 201

    monkeypatch.setattr('thenewboston.direct_messages.services.NEW_CONVERSATION_LIMIT', 1)
    assert authenticated_api_client.post(url(dmitry), {'content': 'Hello'}).status_code == 201
