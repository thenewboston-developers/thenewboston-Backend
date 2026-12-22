from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from thenewboston.chat_rooms.models import (
    Membership,
    Room,
    RoomMessage,
    RoomMessageComment,
    RoomMessageLike,
    RoomMessageReaction,
    RoomRestriction,
)
from thenewboston.direct_messages.consumers import DirectMessageConsumer
from thenewboston.general.enums import NotificationType
from thenewboston.notifications.models import Notification
from thenewboston.social.models import Post

pytestmark = pytest.mark.django_db


def url(message, suffix=''):
    return f'/api/rooms/{message.room_id}/messages/{message.pk}{suffix}'


def comment_url(comment):
    return url(comment.message, f'/comments/{comment.pk}')


@pytest.fixture(autouse=True)
def in_memory_channel_layer(settings):
    settings.CHANNEL_LAYERS = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}


@pytest.fixture(autouse=True)
def notification_stream():
    with patch('thenewboston.notifications.consumers.NotificationConsumer.stream_notification') as stream:
        yield stream


@pytest.fixture
def message(channel, bucky, dmitry):
    Membership.objects.create(room=channel, user=dmitry)
    return RoomMessage.objects.create(room=channel, sender=bucky, content='A channel post')


def test_channel_comments_are_threaded_editable_and_readable_to_public(
    api_client, authenticated_api_client, dmitry_client, bucky, dmitry, message
):
    response = dmitry_client.post(url(message, '/comments'), {'content': '  A reply  ', 'sender': bucky.pk})
    assert response.status_code == 201
    comment = RoomMessageComment.objects.get()
    assert (comment.sender, comment.content) == (dmitry, 'A reply')
    assert response.data['sender']['id'] == dmitry.pk
    assert response.data['id'] == comment.pk
    assert response.data['edited_date'] is None

    for client in (api_client, authenticated_api_client, dmitry_client):
        assert client.get(url(message, '/comments')).data['results'] == [response.data]
        assert client.get(url(message)).data['comments'] == [response.data]
        listed = client.get(f'/api/rooms/{message.room_id}/messages').data['results']
        assert listed[0]['comments'] == [response.data]

    assert authenticated_api_client.patch(comment_url(comment), {'content': 'Not mine'}).status_code == 403
    edited = dmitry_client.patch(comment_url(comment), {'content': 'Corrected'})
    assert edited.status_code == 200
    assert edited.data['content'] == 'Corrected'
    assert edited.data['edited_date']
    assert api_client.get(url(message)).data['comments'] == [edited.data]
    assert dmitry_client.delete(comment_url(comment)).status_code == 204
    assert api_client.get(url(message)).data['comments'] == []


@pytest.mark.parametrize('content', ['', '  ', 'x' * 4001])
def test_empty_or_oversized_comments_are_rejected(dmitry_client, message, content):
    assert dmitry_client.post(url(message, '/comments'), {'content': content}).status_code == 400
    assert not RoomMessageComment.objects.exists()


def test_comment_retries_do_not_duplicate_and_reusing_id_for_other_content_is_rejected(dmitry_client, message):
    data = {'client_id': str(uuid4()), 'content': 'Once only'}
    first = dmitry_client.post(url(message, '/comments'), data, format='json')
    again = dmitry_client.post(url(message, '/comments'), data, format='json')
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.data == again.data
    assert message.comments.count() == 1
    assert dmitry_client.post(url(message, '/comments'), data | {'content': 'Different'}).status_code == 400


def test_guests_and_nonmembers_read_but_cannot_interact(api_client, outsider_client, message):
    for client, status in ((api_client, 401), (outsider_client, 403)):
        assert client.get(url(message)).status_code == 200
        assert client.get(url(message, '/comments')).status_code == 200
        assert client.get(url(message, '/likes')).status_code == 200
        for response in (
            client.post(url(message, '/comments'), {'content': 'No'}),
            client.post(url(message, '/reactions'), {'emoji': '🔥'}),
            client.delete(url(message, '/reactions'), {'emoji': '🔥'}, format='json'),
            client.put(url(message, '/like')),
            client.delete(url(message, '/like')),
        ):
            assert response.status_code == status
    assert not RoomMessageComment.objects.exists()
    assert not RoomMessageReaction.objects.exists()
    assert not RoomMessageLike.objects.exists()


@pytest.mark.parametrize('kind', [RoomRestriction.Kind.MUTE, RoomRestriction.Kind.BAN])
def test_restricted_members_cannot_write_any_interaction(dmitry_client, dmitry, message, kind):
    comment = RoomMessageComment.objects.create(message=message, sender=dmitry, content='Before')
    RoomRestriction.objects.create(
        room=message.room, user=dmitry, kind=kind, expires_date=timezone.now() + timedelta(hours=1)
    )
    for response in (
        dmitry_client.post(url(message, '/comments'), {'content': 'No'}),
        dmitry_client.patch(comment_url(comment), {'content': 'No'}),
        dmitry_client.post(url(message, '/reactions'), {'emoji': '🔥'}),
        dmitry_client.delete(url(message, '/reactions'), {'emoji': '🔥'}, format='json'),
        dmitry_client.put(url(message, '/like')),
        dmitry_client.delete(url(message, '/like')),
    ):
        assert response.status_code == 403
    comment.refresh_from_db()
    assert comment.content == 'Before'
    assert message.comments.count() == 1
    assert not message.reactions.exists()
    assert not message.likes.exists()


def test_expired_mute_and_membership_changes_are_rechecked(dmitry_client, dmitry, message):
    RoomRestriction.objects.create(
        room=message.room,
        user=dmitry,
        kind=RoomRestriction.Kind.MUTE,
        expires_date=timezone.now() - timedelta(seconds=1),
    )
    assert dmitry_client.post(url(message, '/comments'), {'content': 'Allowed'}).status_code == 201
    message.room.memberships.filter(user=dmitry).delete()
    assert dmitry_client.post(url(message, '/comments'), {'content': 'No longer joined'}).status_code == 403
    assert dmitry_client.put(url(message, '/like')).status_code == 403
    assert dmitry_client.get(url(message)).status_code == 200


def test_group_messages_keep_their_existing_access_and_do_not_gain_channel_interactions(
    api_client, authenticated_api_client, outsider_client, bucky, group
):
    message = RoomMessage.objects.create(room=group, sender=bucky, content='Private')
    assert authenticated_api_client.get(url(message)).status_code == 200
    assert outsider_client.get(url(message)).status_code == 404
    assert api_client.get(url(message)).status_code == 404
    for client in (authenticated_api_client, outsider_client):
        for response in (
            client.get(url(message, '/comments')),
            client.get(url(message, '/likes')),
            client.post(url(message, '/comments'), {'content': 'No'}),
            client.post(url(message, '/reactions'), {'emoji': '🔥'}),
            client.put(url(message, '/like')),
        ):
            assert response.status_code == 404


def test_nested_routes_do_not_accept_another_room_or_parent_message(authenticated_api_client, bucky, message):
    other_room = Room.objects.create(kind=Room.Kind.CHANNEL, name='other-channel', owner=bucky)
    Membership.objects.create(room=other_room, user=bucky)
    other_message = RoomMessage.objects.create(room=message.room, sender=bucky, content='Other post')
    comment = RoomMessageComment.objects.create(message=message, sender=bucky, content='Reply')
    wrong_room = f'/api/rooms/{other_room.pk}/messages/{message.pk}'
    for response in (
        authenticated_api_client.get(wrong_room),
        authenticated_api_client.get(f'{wrong_room}/comments'),
        authenticated_api_client.post(f'{wrong_room}/comments', {'content': 'No'}),
        authenticated_api_client.post(f'{wrong_room}/reactions', {'emoji': '🔥'}),
        authenticated_api_client.put(f'{wrong_room}/like'),
        authenticated_api_client.patch(url(other_message, f'/comments/{comment.pk}'), {'content': 'No'}),
        authenticated_api_client.delete(url(other_message, f'/comments/{comment.pk}')),
    ):
        assert response.status_code == 404
    comment.refresh_from_db()
    assert comment.content == 'Reply'


def test_comment_deletion_respects_room_roles_and_allows_muted_authors_to_remove_their_own(
    authenticated_api_client, dmitry_client, outsider_client, bucky, dmitry, outsider, message
):
    Membership.objects.create(room=message.room, user=outsider)
    message.room.memberships.filter(user=dmitry).update(role=Membership.Role.MODERATOR)
    by_owner = RoomMessageComment.objects.create(message=message, sender=bucky, content='Owner')
    by_member = RoomMessageComment.objects.create(message=message, sender=outsider, content='Member')
    by_moderator = RoomMessageComment.objects.create(message=message, sender=dmitry, content='Moderator')
    assert outsider_client.delete(comment_url(by_moderator)).status_code == 403
    assert dmitry_client.delete(comment_url(by_owner)).status_code == 403
    assert dmitry_client.delete(comment_url(by_member)).status_code == 204
    assert authenticated_api_client.delete(comment_url(by_moderator)).status_code == 204

    own = RoomMessageComment.objects.create(message=message, sender=outsider, content='Take back')
    RoomRestriction.objects.create(room=message.room, user=outsider, kind=RoomRestriction.Kind.MUTE)
    assert outsider_client.delete(comment_url(own)).status_code == 204
    assert list(message.comments.values_list('pk', flat=True)) == [by_owner.pk]


def test_reactions_toggle_independently_and_retries_are_idempotent(
    api_client, authenticated_api_client, dmitry_client, bucky, dmitry, message
):
    first = dmitry_client.post(url(message, '/reactions'), {'emoji': '🔥'})
    again = dmitry_client.post(url(message, '/reactions'), {'emoji': '🔥'})
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.data == again.data
    authenticated_api_client.post(url(message, '/reactions'), {'emoji': '🔥'})
    dmitry_client.post(url(message, '/reactions'), {'emoji': '👍'})
    removed = dmitry_client.delete(url(message, '/reactions'), {'emoji': '🔥'}, format='json')
    repeated = dmitry_client.delete(url(message, '/reactions'), {'emoji': '🔥'}, format='json')
    assert removed.status_code == repeated.status_code == 200
    assert removed.data == repeated.data
    assert removed.data['reactions'] == [
        {'emoji': '🔥', 'count': 1, 'user_ids': [bucky.pk], 'usernames': ['bucky']},
        {'emoji': '👍', 'count': 1, 'user_ids': [dmitry.pk], 'usernames': ['dmitry']},
    ]
    assert api_client.get(url(message)).data['reactions'] == removed.data['reactions']


@pytest.mark.parametrize('emoji', ['', 'nice', '<script>', '🔥' * 33, None, 5])
def test_reactions_require_valid_emoji(dmitry_client, message, emoji):
    assert dmitry_client.post(url(message, '/reactions'), {'emoji': emoji}, format='json').status_code == 400
    assert dmitry_client.delete(url(message, '/reactions'), {'emoji': emoji}, format='json').status_code == 400
    assert not message.reactions.exists()


def test_likes_counts_viewer_state_and_people_stay_in_sync(api_client, dmitry_client, dmitry, message):
    first = dmitry_client.put(url(message, '/like'))
    again = dmitry_client.put(url(message, '/like'))
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.data == again.data == {'like_count': 1, 'is_liked': True}
    assert dmitry_client.get(url(message)).data['is_liked'] is True
    public = api_client.get(url(message)).data
    assert public['like_count'] == 1
    assert public['is_liked'] is False
    likes = api_client.get(url(message, '/likes')).data
    assert likes['count'] == 1
    assert [row['user']['id'] for row in likes['results']] == [dmitry.pk]
    assert dmitry_client.delete(url(message, '/like')).data == {'like_count': 0, 'is_liked': False}
    assert dmitry_client.delete(url(message, '/like')).data == {'like_count': 0, 'is_liked': False}
    assert api_client.get(url(message, '/likes')).data['results'] == []


def test_interactions_invalidate_the_parent_message_after_commit_without_changing_read_cursors(
    dmitry_client, dmitry, message, django_capture_on_commit_callbacks
):
    membership = message.room.memberships.get(user=dmitry)
    membership.last_read_message_id = message.pk
    membership.save()
    with patch.object(DirectMessageConsumer, 'stream_channel_change') as stream:
        with django_capture_on_commit_callbacks(execute=True):
            created = dmitry_client.post(url(message, '/comments'), {'content': 'New reply'})
            comment_id = created.data['id']
            dmitry_client.patch(url(message, f'/comments/{comment_id}'), {'content': 'Edit reply'})
            dmitry_client.post(url(message, '/reactions'), {'emoji': '🔥'})
            dmitry_client.put(url(message, '/like'))
            stream.assert_not_called()
        assert len(stream.call_args_list) == 4
        assert all(call.args == (message.room_id, 'message', message.pk) for call in stream.call_args_list)
        stream.reset_mock()
        with django_capture_on_commit_callbacks(execute=True):
            dmitry_client.delete(url(message, f'/comments/{comment_id}'))
            dmitry_client.delete(url(message, '/reactions'), {'emoji': '🔥'}, format='json')
            dmitry_client.delete(url(message, '/like'))
        assert len(stream.call_args_list) == 3
        assert all(call.args == (message.room_id, 'message', message.pk) for call in stream.call_args_list)
    membership.refresh_from_db()
    assert membership.last_read_message_id == message.pk
    assert message.room.messages.count() == 1


def test_notifications_target_the_channel_post_or_comment_and_deduplicate_reactions(
    authenticated_api_client, dmitry_client, bucky, dmitry, message, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        authenticated_api_client.post(url(message, '/comments'), {'content': 'My update'})
        authenticated_api_client.post(url(message, '/reactions'), {'emoji': '👀'})
        authenticated_api_client.put(url(message, '/like'))
    assert not Notification.objects.exists()
    with django_capture_on_commit_callbacks(execute=True):
        created = dmitry_client.post(url(message, '/comments'), {'content': 'A reply'})
        dmitry_client.post(url(message, '/reactions'), {'emoji': '🔥'})
        dmitry_client.post(url(message, '/reactions'), {'emoji': '👍'})
        dmitry_client.delete(url(message, '/reactions'), {'emoji': '🔥'}, format='json')
        dmitry_client.post(url(message, '/reactions'), {'emoji': '🔥'})
        dmitry_client.put(url(message, '/like'))
        dmitry_client.put(url(message, '/like'))
    notices = list(Notification.objects.filter(owner=bucky))
    assert len(notices) == 3
    assert {notice.payload['activity'] for notice in notices} == {'comment', 'reaction', 'like'}
    for notice in notices:
        payload = notice.payload
        assert payload['notification_type'] == NotificationType.CHAT_ROOM_ACTIVITY.value
        assert payload['room_id'] == message.room_id
        assert payload['room_name'] == message.room.name
        assert payload['message_id'] == message.pk
        assert payload['actor']['id'] == dmitry.pk
        if payload['activity'] == 'comment':
            assert payload['comment_id'] == created.data['id']
            assert payload['preview'] == 'A reply'


def test_comment_mentions_notify_only_relevant_users_once(
    dmitry_client, bucky, dmitry, outsider, message, django_capture_on_commit_callbacks
):
    data = {'content': '@bucky @outsider @dmitry', 'mentioned_user_ids': [bucky.pk, outsider.pk, dmitry.pk]}
    with django_capture_on_commit_callbacks(execute=True):
        created = dmitry_client.post(url(message, '/comments'), data, format='json')
    assert created.status_code == 201
    assert set(Notification.objects.values_list('owner_id', flat=True)) == {bucky.pk, outsider.pk}
    assert Notification.objects.count() == 2
    assert all(notice.payload['comment_id'] == created.data['id'] for notice in Notification.objects.all())
    assert all(notice.payload['activity'] == 'mention' for notice in Notification.objects.all())


def test_editing_mentions_notifies_new_targets_once_and_removes_stale_notices(
    dmitry_client, bucky, outsider, message, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        created = dmitry_client.post(url(message, '/comments'), {'content': 'Original reply'})
    target = url(message, f'/comments/{created.data["id"]}')
    edit = {'content': '@outsider Updated reply', 'mentioned_user_ids': [outsider.pk]}
    with django_capture_on_commit_callbacks(execute=True):
        assert dmitry_client.patch(target, edit, format='json').status_code == 200
        assert dmitry_client.patch(target, edit, format='json').status_code == 200
    assert Notification.objects.filter(owner=outsider).count() == 1
    assert Notification.objects.filter(owner=bucky).count() == 1
    with django_capture_on_commit_callbacks(execute=True):
        assert dmitry_client.patch(target, {'content': 'No mention now'}).status_code == 200
    assert not Notification.objects.filter(owner=outsider).exists()
    assert Notification.objects.filter(owner=bucky).count() == 1


def test_deleting_a_comment_and_post_removes_their_notifications_and_interactions(
    dmitry_client, message, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        created = dmitry_client.post(url(message, '/comments'), {'content': 'Reply'})
        dmitry_client.put(url(message, '/like'))
        dmitry_client.post(url(message, '/reactions'), {'emoji': '🔥'})
    assert Notification.objects.count() == 3
    comment = RoomMessageComment.objects.get(pk=created.data['id'])
    deleted_comment_id = comment.pk
    comment.delete()
    assert Notification.objects.count() == 2
    assert not Notification.objects.filter(payload__comment_id=deleted_comment_id).exists()
    message.delete()
    assert not Notification.objects.exists()
    assert not RoomMessageComment.objects.exists()
    assert not RoomMessageLike.objects.exists()
    assert not RoomMessageReaction.objects.exists()


def test_channel_posts_and_interactions_do_not_appear_as_general_feed_posts(dmitry_client, message):
    dmitry_client.post(url(message, '/comments'), {'content': 'Reply'})
    dmitry_client.post(url(message, '/reactions'), {'emoji': '🔥'})
    dmitry_client.put(url(message, '/like'))
    assert not Post.objects.exists()
    assert dmitry_client.get('/api/posts').data['results'] == []


def test_interactions_are_loaded_without_a_query_per_message(api_client, bucky, dmitry, message):
    def populate(target):
        RoomMessageComment.objects.create(message=target, sender=dmitry, content='Reply')
        RoomMessageLike.objects.create(message=target, user=dmitry)
        RoomMessageReaction.objects.create(message=target, user=dmitry, emoji='🔥')

    def count_queries():
        with CaptureQueriesContext(connection) as queries:
            response = api_client.get(f'/api/rooms/{message.room_id}/messages')
            assert response.status_code == 200
        return len(queries)

    populate(message)
    first_count = count_queries()
    for number in range(5):
        populate(RoomMessage.objects.create(room=message.room, sender=bucky, content=str(number)))
    assert count_queries() == first_count


def test_comment_tip_moves_coins_once_even_if_request_is_retried(
    dmitry_client, bucky_tnb_wallet, dmitry_tnb_wallet, message
):
    sender_balance = dmitry_tnb_wallet.balance
    recipient_balance = bucky_tnb_wallet.balance
    data = {
        'client_id': str(uuid4()),
        'content': 'Thanks',
        'price_amount': 5,
        'price_currency': dmitry_tnb_wallet.currency_id,
    }
    first = dmitry_client.post(url(message, '/comments'), data, format='json')
    again = dmitry_client.post(url(message, '/comments'), data, format='json')
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.data == again.data
    assert first.data['price_amount'] == 5
    assert first.data['price_currency']['ticker'] == 'TNB'
    dmitry_tnb_wallet.refresh_from_db()
    bucky_tnb_wallet.refresh_from_db()
    assert dmitry_tnb_wallet.balance == sender_balance - 5
    assert bucky_tnb_wallet.balance == recipient_balance + 5
    assert message.comments.count() == 1
    totals = dmitry_client.get(url(message)).data['tip_amounts']
    assert totals[0]['total_amount'] == 5
    # Editing the words must neither rewrite the receipt nor send another transfer.
    edited = dmitry_client.patch(
        url(message, f'/comments/{first.data["id"]}'),
        {'content': 'Thanks again', 'price_amount': 900, 'price_currency': None},
        format='json',
    )
    assert edited.status_code == 200
    assert edited.data['price_amount'] == 5
    assert edited.data['price_currency']['ticker'] == 'TNB'
    dmitry_tnb_wallet.refresh_from_db()
    bucky_tnb_wallet.refresh_from_db()
    assert dmitry_tnb_wallet.balance == sender_balance - 5
    assert bucky_tnb_wallet.balance == recipient_balance + 5


def test_invalid_tip_does_not_create_comment_or_move_coins(
    authenticated_api_client, dmitry_client, bucky_tnb_wallet, dmitry_tnb_wallet, message
):
    own_tip = {
        'client_id': str(uuid4()),
        'content': 'Tip',
        'price_amount': 5,
        'price_currency': bucky_tnb_wallet.currency_id,
    }
    assert authenticated_api_client.post(url(message, '/comments'), own_tip, format='json').status_code == 400
    assert (
        dmitry_client.post(url(message, '/comments'), own_tip | {'client_id': None}, format='json').status_code == 400
    )
    too_much = own_tip | {'client_id': str(uuid4()), 'price_amount': dmitry_tnb_wallet.balance + 1}
    assert dmitry_client.post(url(message, '/comments'), too_much, format='json').status_code == 400
    bucky_tnb_wallet.refresh_from_db()
    dmitry_tnb_wallet.refresh_from_db()
    assert bucky_tnb_wallet.balance == dmitry_tnb_wallet.balance == 1000
    assert not message.comments.exists()
