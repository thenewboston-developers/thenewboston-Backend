import pytest

from thenewboston.direct_messages.models import Conversation

URL = '/api/conversations'


@pytest.mark.django_db
def test_inbox_is_empty_before_anyone_writes(authenticated_api_client):
    response = authenticated_api_client.get(URL)

    assert response.status_code == 200
    assert response.data['count'] == 0
    assert response.data['results'] == []
    assert response.data['unread_count'] == 0


@pytest.mark.django_db
def test_inbox_lists_conversations_with_the_latest_message_first(
    authenticated_api_client, bucky, dmitry, make_member, nobody_online, write
):
    zoe = make_member(username='zoe')
    write(dmitry, bucky, 'From Dmitry')
    write(bucky, zoe, 'To Zoe')
    latest = write(dmitry, bucky, 'Again from Dmitry')
    nobody_online.add(dmitry.pk)

    response = authenticated_api_client.get(URL)

    assert response.status_code == 200
    assert response.data['count'] == 2
    assert response.data['unread_count'] == 2
    with_dmitry, with_zoe = response.data['results']
    assert with_dmitry == {
        'created_date': with_dmitry['created_date'],
        'id': latest.conversation_id,
        'is_blocked_by_me': False,
        'is_blocked_by_user': False,
        'last_message': {
            'client_id': None,
            'content': 'Again from Dmitry',
            'conversation': latest.conversation_id,
            'created_date': with_dmitry['last_message']['created_date'],
            'edited_date': None,
            'id': latest.pk,
            'price_amount': None,
            'price_currency': None,
            'sender': dmitry.pk,
        },
        'last_read_message_id': 0,
        'unread_count': 2,
        'user': {
            'avatar': None,
            'avatar_thumbnail': None,
            'id': dmitry.pk,
            'is_online': True,
            'username': 'dmitry',
        },
        'user_last_read_message_id': latest.pk,
    }
    assert with_zoe['user']['username'] == 'zoe'
    assert with_zoe['user']['is_online'] is False
    assert with_zoe['unread_count'] == 0
    assert with_zoe['last_message']['content'] == 'To Zoe'


@pytest.mark.django_db
def test_inbox_shows_only_the_conversations_of_the_member(authenticated_api_client, dmitry, make_member, write):
    write(dmitry, make_member())

    response = authenticated_api_client.get(URL)

    assert response.data['count'] == 0
    assert response.data['unread_count'] == 0


@pytest.mark.django_db
def test_inbox_leaves_out_a_conversation_whose_messages_were_all_deleted(
    authenticated_api_client, bucky, dmitry, dmitry_api_client, write
):
    message = write(dmitry, bucky)

    assert dmitry_api_client.delete(f'{URL}/{bucky.pk}/messages/{message.pk}').status_code == 204

    assert Conversation.objects.count() == 1
    assert authenticated_api_client.get(URL).data['results'] == []
    assert dmitry_api_client.get(URL).data['results'] == []


@pytest.mark.django_db
def test_inbox_is_read_in_pages(authenticated_api_client, bucky, make_member, write):
    for _ in range(3):
        write(make_member(), bucky)

    first = authenticated_api_client.get(URL, {'page_size': 2})
    second = authenticated_api_client.get(URL, {'page': 2, 'page_size': 2})

    assert first.data['count'] == 3
    assert len(first.data['results']) == 2
    assert len(second.data['results']) == 1
    # The count of everything unread, not of the page
    assert first.data['unread_count'] == second.data['unread_count'] == 3


@pytest.mark.django_db
def test_inbox_takes_the_same_queries_however_many_conversations_it_lists(
    authenticated_api_client, bucky, make_member, write, django_assert_max_num_queries
):
    for _ in range(5):
        write(make_member(), bucky)

    # Count, page, blocks and the total of unread messages
    with django_assert_max_num_queries(6):
        response = authenticated_api_client.get(URL)

    assert len(response.data['results']) == 5


@pytest.mark.django_db
def test_unread_count_adds_up_every_conversation(authenticated_api_client, bucky, dmitry, make_member, write):
    write(dmitry, bucky)
    write(dmitry, bucky)
    write(make_member(), bucky)
    # What the member wrote is not unread to them
    write(bucky, make_member())

    response = authenticated_api_client.get(f'{URL}/unread-count')

    assert response.status_code == 200
    assert response.data == {'unread_count': 3}
