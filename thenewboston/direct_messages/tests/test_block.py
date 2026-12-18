import pytest

from thenewboston.direct_messages.models import Conversation, DirectMessage, DirectMessageBlock


def block_url(user):
    return f'/api/conversations/{user.pk}/block'


def messages_url(user):
    return f'/api/conversations/{user.pk}/messages'


@pytest.mark.django_db
def test_blocking_stops_messages_in_both_directions(authenticated_api_client, dmitry_api_client, bucky, dmitry, write):
    write(dmitry, bucky, 'Before')

    response = authenticated_api_client.post(block_url(dmitry))

    assert response.status_code == 200
    assert response.data['conversation']['is_blocked_by_me'] is True
    assert response.data['conversation']['is_blocked_by_user'] is False
    assert DirectMessageBlock.objects.get().blocker == bucky

    from_blocked = dmitry_api_client.post(messages_url(bucky), {'content': 'Why?'})
    from_blocker = authenticated_api_client.post(messages_url(dmitry), {'content': 'Because'})

    assert from_blocked.status_code == 403
    assert from_blocked.data['message'] == 'You cannot send messages to this member.'
    assert from_blocker.status_code == 403
    assert from_blocker.data['message'] == 'Unblock this member to send them a message.'
    assert DirectMessage.objects.count() == 1
    # Nothing is lost, and each of the two is told what stands in the way
    for_blocked = dmitry_api_client.get(messages_url(bucky)).data
    assert [message['content'] for message in for_blocked['results']] == ['Before']
    assert for_blocked['conversation']['is_blocked_by_me'] is False
    assert for_blocked['conversation']['is_blocked_by_user'] is True
    assert dmitry_api_client.get('/api/conversations').data['results'][0]['is_blocked_by_user'] is True
    assert authenticated_api_client.get('/api/conversations').data['results'][0]['is_blocked_by_me'] is True


@pytest.mark.django_db
def test_unblocking_lets_messages_through_again(authenticated_api_client, dmitry_api_client, bucky, dmitry):
    authenticated_api_client.post(block_url(dmitry))

    response = authenticated_api_client.delete(block_url(dmitry))

    assert response.status_code == 200
    assert response.data['conversation']['is_blocked_by_me'] is False
    assert not DirectMessageBlock.objects.exists()
    assert dmitry_api_client.post(messages_url(bucky), {'content': 'Hello'}).status_code == 201


@pytest.mark.django_db
def test_member_can_be_blocked_before_ever_writing(authenticated_api_client, dmitry_api_client, bucky, dmitry):
    response = authenticated_api_client.post(block_url(dmitry))

    assert response.data['conversation']['id'] is None
    assert response.data['conversation']['is_blocked_by_me'] is True
    assert dmitry_api_client.post(messages_url(bucky), {'content': 'Hello'}).status_code == 403
    # A refused message does not begin a conversation either
    assert not Conversation.objects.exists()


@pytest.mark.django_db
def test_blocking_and_unblocking_twice_changes_nothing(authenticated_api_client, dmitry):
    assert authenticated_api_client.post(block_url(dmitry)).status_code == 200
    assert authenticated_api_client.post(block_url(dmitry)).status_code == 200
    assert DirectMessageBlock.objects.count() == 1

    assert authenticated_api_client.delete(block_url(dmitry)).status_code == 200
    assert authenticated_api_client.delete(block_url(dmitry)).status_code == 200
    assert not DirectMessageBlock.objects.exists()


@pytest.mark.django_db
def test_each_member_removes_only_their_own_block(authenticated_api_client, dmitry_api_client, bucky, dmitry):
    authenticated_api_client.post(block_url(dmitry))
    dmitry_api_client.post(block_url(bucky))

    response = dmitry_api_client.delete(block_url(bucky))

    assert response.data['conversation']['is_blocked_by_me'] is False
    assert response.data['conversation']['is_blocked_by_user'] is True
    assert dmitry_api_client.post(messages_url(bucky), {'content': 'Hello'}).status_code == 403


@pytest.mark.django_db
def test_block_concerns_only_the_two_members(authenticated_api_client, bucky, dmitry, make_member):
    zoe = make_member()
    authenticated_api_client.post(block_url(dmitry))

    assert authenticated_api_client.post(messages_url(zoe), {'content': 'Hello'}).status_code == 201
    assert authenticated_api_client.get(messages_url(zoe)).data['conversation']['is_blocked_by_me'] is False


@pytest.mark.django_db
@pytest.mark.parametrize('method', ('post', 'delete'))
def test_member_cannot_block_themselves_or_nobody(authenticated_api_client, bucky, method):
    assert getattr(authenticated_api_client, method)(block_url(bucky)).status_code == 404
    assert getattr(authenticated_api_client, method)(f'/api/conversations/{bucky.pk + 1000}/block').status_code == 404
    assert not DirectMessageBlock.objects.exists()


@pytest.mark.django_db
def test_messages_cannot_be_edited_while_blocked_but_can_be_taken_back(
    authenticated_api_client, dmitry_api_client, bucky, dmitry, write
):
    first = write(dmitry, bucky, 'First')
    second = write(dmitry, bucky, 'Second')
    authenticated_api_client.post(block_url(dmitry))

    edited = dmitry_api_client.patch(f'{messages_url(bucky)}/{first.pk}', {'content': 'Something else'})
    deleted = dmitry_api_client.delete(f'{messages_url(bucky)}/{second.pk}')

    assert edited.status_code == 403
    assert deleted.status_code == 204
    assert [message.content for message in DirectMessage.objects.all()] == ['First']
