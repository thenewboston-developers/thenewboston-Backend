import pytest
from django.contrib.auth import get_user_model


@pytest.fixture
def admin_client(client, db):
    client.force_login(get_user_model().objects.create_superuser(username='admin', password='pass1234'))
    return client


@pytest.mark.django_db
@pytest.mark.parametrize('model', ('conversation', 'directmessage', 'directmessageblock'))
def test_admin_lists_and_shows_direct_messages(
    admin_client, bucky, dmitry, write, model, django_assert_max_num_queries
):
    from thenewboston.direct_messages.models import Conversation, DirectMessage, DirectMessageBlock

    for number in range(3):
        write(bucky, dmitry, f'Message {number}')
    DirectMessageBlock.objects.create(blocker=bucky, blocked=dmitry)
    instance = {'conversation': Conversation, 'directmessage': DirectMessage, 'directmessageblock': DirectMessageBlock}[
        model
    ].objects.first()

    # Session, user, count twice and the page
    with django_assert_max_num_queries(7):
        changelist = admin_client.get(f'/admin/direct_messages/{model}/')
    detail = admin_client.get(f'/admin/direct_messages/{model}/{instance.pk}/change/')

    assert changelist.status_code == 200
    assert detail.status_code == 200
    # The list names who wrote, never what
    assert 'Message 0' not in changelist.content.decode()
