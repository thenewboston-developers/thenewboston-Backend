import pytest

from thenewboston.direct_messages.models import Conversation, DirectMessage


def url(user, message):
    return f'/api/conversations/{user.pk}/messages/{message.pk}'


@pytest.mark.django_db
def test_sender_edits_a_message(authenticated_api_client, bucky, dmitry, write):
    message = write(bucky, dmitry, 'Helo')

    response = authenticated_api_client.patch(url(dmitry, message), {'content': 'Hello'})

    assert response.status_code == 200
    assert response.data['content'] == 'Hello'
    assert response.data['edited_date'] is not None
    message.refresh_from_db()
    assert message.content == 'Hello'
    assert message.edited_date is not None
    # An edit is not a new message
    conversation = Conversation.objects.get()
    assert conversation.get_unread_count(dmitry.pk) == 1
    assert conversation.last_message_date == message.created_date


@pytest.mark.django_db
def test_saving_the_same_text_is_not_an_edit(authenticated_api_client, bucky, dmitry, write):
    message = write(bucky, dmitry, 'Hello')

    response = authenticated_api_client.patch(url(dmitry, message), {'content': ' Hello '})

    assert response.status_code == 200
    assert response.data['edited_date'] is None


@pytest.mark.django_db
@pytest.mark.parametrize('content', ('', '   ', 'x' * 4001))
def test_edited_message_must_have_valid_content(authenticated_api_client, bucky, dmitry, write, content):
    message = write(bucky, dmitry, 'Hello')

    response = authenticated_api_client.patch(url(dmitry, message), {'content': content})

    assert response.status_code == 400
    assert DirectMessage.objects.get().content == 'Hello'


@pytest.mark.django_db
@pytest.mark.parametrize('method', ('patch', 'delete'))
def test_only_the_sender_changes_a_message(authenticated_api_client, bucky, dmitry, write, method):
    message = write(dmitry, bucky, 'From Dmitry')

    response = getattr(authenticated_api_client, method)(url(dmitry, message), {'content': 'From Bucky'})

    assert response.status_code == 403
    assert DirectMessage.objects.get().content == 'From Dmitry'


@pytest.mark.django_db
@pytest.mark.parametrize('method', ('patch', 'delete'))
def test_message_is_found_only_in_its_own_conversation(
    authenticated_api_client, bucky, dmitry, make_member, write, method
):
    zoe = make_member()
    own = write(bucky, dmitry, 'To Dmitry')
    foreign = write(dmitry, zoe, 'Not for Bucky')
    write(bucky, zoe)
    client_method = getattr(authenticated_api_client, method)

    # A message of a conversation the member is not in, their own message under another member, nothing at all
    assert client_method(url(dmitry, foreign), {'content': 'Changed'}).status_code == 404
    assert client_method(url(zoe, foreign), {'content': 'Changed'}).status_code == 404
    assert client_method(url(zoe, own), {'content': 'Changed'}).status_code == 404
    assert client_method(url(make_member(), own), {'content': 'Changed'}).status_code == 404
    assert client_method(f'/api/conversations/{dmitry.pk}/messages/{2**70}', {'content': 'Changed'}).status_code == 404
    assert DirectMessage.objects.count() == 3
    assert not DirectMessage.objects.filter(content='Changed').exists()


@pytest.mark.django_db
def test_sender_deletes_a_message_for_both_members(authenticated_api_client, dmitry_api_client, bucky, dmitry, write):
    first = write(bucky, dmitry, 'First')
    second = write(bucky, dmitry, 'Second')

    response = authenticated_api_client.delete(url(dmitry, second))

    assert response.status_code == 204
    assert list(DirectMessage.objects.all()) == [first]
    conversation = Conversation.objects.get()
    # The one before it is the latest again, and one message less is unread
    assert conversation.last_message == first
    assert conversation.last_message_date == first.created_date
    assert conversation.get_unread_count(dmitry.pk) == 1
    assert [
        message['id'] for message in dmitry_api_client.get(f'/api/conversations/{bucky.pk}/messages').data['results']
    ] == [first.pk]


@pytest.mark.django_db
def test_deleting_a_message_that_was_read_leaves_the_unread_count(authenticated_api_client, bucky, dmitry, write):
    first = write(bucky, dmitry, 'First')
    dmitry_reads = Conversation.objects.get()
    dmitry_reads.set_read_state(dmitry.pk, last_read_message_id=first.pk, unread_count=0)
    dmitry_reads.save()
    write(bucky, dmitry, 'Second')

    authenticated_api_client.delete(url(dmitry, first))

    conversation = Conversation.objects.get()
    assert conversation.get_unread_count(dmitry.pk) == 1
    assert conversation.last_message.content == 'Second'


@pytest.mark.django_db
def test_conversation_goes_on_after_its_only_message_is_deleted(authenticated_api_client, bucky, dmitry, write):
    message = write(bucky, dmitry)

    authenticated_api_client.delete(url(dmitry, message))

    conversation = Conversation.objects.get()
    assert conversation.last_message is None
    assert conversation.last_message_date is None
    assert conversation.get_unread_count(dmitry.pk) == 0

    response = authenticated_api_client.post(f'/api/conversations/{dmitry.pk}/messages', {'content': 'Hello again'})

    assert response.status_code == 201
    assert response.data['conversation']['id'] == conversation.pk
