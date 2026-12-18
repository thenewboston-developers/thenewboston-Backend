import pytest

from thenewboston.direct_messages.models import Conversation


def url(user):
    return f'/api/conversations/{user.pk}/read'


@pytest.mark.django_db
def test_reading_a_conversation_clears_what_was_unread(authenticated_api_client, bucky, dmitry, make_member, write):
    write(dmitry, bucky)
    latest = write(dmitry, bucky)
    write(make_member(), bucky)

    response = authenticated_api_client.post(url(dmitry))

    assert response.status_code == 200
    assert response.data['conversation']['unread_count'] == 0
    assert response.data['conversation']['last_read_message_id'] == latest.pk
    # What is left in the other conversations
    assert response.data['unread_count'] == 1
    conversation = Conversation.objects.get(pk=latest.conversation_id)
    assert conversation.get_unread_count(bucky.pk) == 0
    assert conversation.get_last_read_message_id(bucky.pk) == latest.pk
    # What the other member has read is theirs
    assert conversation.get_last_read_message_id(dmitry.pk) == latest.pk
    assert conversation.get_unread_count(dmitry.pk) == 0


@pytest.mark.django_db
def test_reading_up_to_a_message_leaves_the_later_ones_unread(authenticated_api_client, bucky, dmitry, write):
    first = write(dmitry, bucky)
    write(dmitry, bucky)
    write(dmitry, bucky)

    response = authenticated_api_client.post(url(dmitry), {'message_id': first.pk})

    assert response.data['conversation']['unread_count'] == 2
    assert response.data['conversation']['last_read_message_id'] == first.pk
    assert response.data['unread_count'] == 2


@pytest.mark.django_db
def test_what_was_read_stays_read(authenticated_api_client, bucky, dmitry, write):
    first = write(dmitry, bucky)
    latest = write(dmitry, bucky)
    authenticated_api_client.post(url(dmitry))

    response = authenticated_api_client.post(url(dmitry), {'message_id': first.pk})

    assert response.data['conversation']['last_read_message_id'] == latest.pk
    assert response.data['conversation']['unread_count'] == 0


@pytest.mark.django_db
def test_a_message_that_is_not_there_yet_cannot_be_read(authenticated_api_client, bucky, dmitry, write):
    latest = write(dmitry, bucky)

    response = authenticated_api_client.post(url(dmitry), {'message_id': latest.pk + 1000})

    assert response.data['conversation']['last_read_message_id'] == latest.pk

    write(dmitry, bucky)

    assert Conversation.objects.get().get_unread_count(bucky.pk) == 1


@pytest.mark.django_db
@pytest.mark.parametrize('data', ({'message_id': 0}, {'message_id': 'latest'}, {'message_id': 2**63}))
def test_message_that_was_read_must_be_a_message_id(authenticated_api_client, dmitry, data):
    assert authenticated_api_client.post(url(dmitry), data).status_code == 400


@pytest.mark.django_db
def test_reading_a_conversation_that_has_not_begun_changes_nothing(authenticated_api_client, bucky, dmitry):
    response = authenticated_api_client.post(url(dmitry))

    assert response.status_code == 200
    assert response.data['conversation']['id'] is None
    assert response.data['unread_count'] == 0
    assert not Conversation.objects.exists()
    assert authenticated_api_client.post(url(bucky)).status_code == 404
