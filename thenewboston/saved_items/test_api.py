from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from thenewboston.chat_rooms.models import Membership, Room
from thenewboston.direct_messages.services import new_conversation
from thenewboston.notifications.models import Notification
from thenewboston.saved_items.models import SavedItem
from thenewboston.social.models import Post

pytestmark = pytest.mark.django_db

URL = '/api/saved-items'
KEYS = f'{URL}/keys'


def test_only_signed_in_members_can_read_or_change_saves(api_client):
    assert api_client.get(URL).status_code == 401
    assert api_client.get(KEYS).status_code == 401
    assert api_client.put(f'{URL}/post/1').status_code == 401
    assert api_client.delete(f'{URL}/post/1').status_code == 401


def test_saves_are_private_to_each_reader_and_retries_are_safe(authenticated_api_client, api_client, bucky, dmitry):
    api_client.force_authenticate(dmitry)
    post = Post.objects.create(owner=dmitry, content='Shared with everyone')
    path = f'{URL}/post/{post.pk}'
    for _ in range(2):
        assert authenticated_api_client.put(path, {'owner': dmitry.pk}).status_code == 204
    assert SavedItem.objects.get().owner == bucky
    assert api_client.get(URL).data['count'] == 0
    assert api_client.get(KEYS).data == []
    assert api_client.put(path).status_code == 204

    for _ in range(2):
        assert authenticated_api_client.delete(path).status_code == 204
    assert authenticated_api_client.get(KEYS).data == []
    assert api_client.get(KEYS).data == [{'kind': 'post', 'target_id': post.pk}]
    assert not Notification.objects.exists()


def test_saved_replies_and_image_posts_follow_the_source(authenticated_api_client, bucky, dmitry):
    post = Post.objects.create(owner=dmitry)
    image = post.images.create(owner=dmitry, image='images/tree.jpg')
    comment = post.comments.create(owner=bucky, content='Beautiful')
    assert authenticated_api_client.put(f'{URL}/post/{post.pk}').status_code == 204
    assert authenticated_api_client.put(f'{URL}/comment/{comment.pk}').status_code == 204

    comment.content = 'Beautiful tree'
    comment.save()
    reply, original = authenticated_api_client.get(URL).data['results']
    assert (reply['kind'], reply['target_id'], reply['post_id']) == ('comment', comment.pk, post.pk)
    assert reply['author']['id'] == bucky.pk
    assert reply['content'] == 'Beautiful tree'
    assert reply['images'] == []
    assert original['post_id'] == post.pk
    assert original['author']['username'] == dmitry.username
    assert original['images'][0]['id'] == image.pk
    assert original['images'][0]['image'].endswith('images/tree.jpg')
    assert original['saved_at'] and original['created_date']

    post.delete()
    assert authenticated_api_client.get(KEYS).data == []
    assert not SavedItem.objects.exists()


def test_self_messages_are_separate_from_bookmarks(authenticated_api_client, api_client, bucky, dmitry):
    conversation = new_conversation(bucky, bucky)
    conversation.save()
    note = conversation.messages.create(sender=bucky, content='Only me')
    path = f'{URL}/direct_message/{note.pk}'
    assert authenticated_api_client.get(URL).data['results'] == []
    assert authenticated_api_client.put(path).status_code == 204
    saved = authenticated_api_client.get(URL).data['results'][0]
    assert saved['other_user']['id'] == saved['author']['id'] == bucky.pk
    api_client.force_authenticate(dmitry)
    assert api_client.put(path).status_code == 404
    assert authenticated_api_client.delete(path).status_code == 204
    assert conversation.messages.get().content == 'Only me'


def test_both_dm_participants_can_save_a_receipt_but_outsiders_cannot(
    authenticated_api_client, api_client, bucky, dmitry, tnb_currency
):
    conversation = new_conversation(bucky, dmitry)
    conversation.save()
    receipt = conversation.messages.create(
        sender=bucky, content='', price_amount=5, price_currency=tnb_currency, client_id=uuid4()
    )
    path = f'{URL}/direct_message/{receipt.pk}'
    api_client.force_authenticate(dmitry)
    for client, other in ((authenticated_api_client, dmitry), (api_client, bucky)):
        assert client.put(path).status_code == 204
        saved = client.get(URL).data['results'][0]
        assert saved['author']['id'] == bucky.pk
        assert saved['other_user']['id'] == other.pk
        assert saved['price_amount'] == 5
        assert saved['price_currency']['ticker'] == 'TNB'

    api_client.force_authenticate(baker.make('users.User'))
    assert api_client.put(path).status_code == 404
    assert api_client.get(KEYS).data == []
    assert api_client.get(URL).data['count'] == 0


def test_private_group_access_is_rechecked_but_public_channels_do_not_require_membership(
    authenticated_api_client, bucky, dmitry
):
    group = Room.objects.create(owner=dmitry, kind=Room.Kind.GROUP, name='Private')
    channel = Room.objects.create(owner=dmitry, kind=Room.Kind.CHANNEL, name='public')
    private = group.messages.create(sender=dmitry, content='Members only')
    public = channel.messages.create(sender=dmitry, content='For everyone')
    path = f'{URL}/room_message/{private.pk}'
    assert authenticated_api_client.put(path).status_code == 404
    assert authenticated_api_client.put(f'{URL}/room_message/{public.pk}').status_code == 204
    membership = Membership.objects.create(room=group, user=bucky)
    assert authenticated_api_client.put(path).status_code == 204
    assert authenticated_api_client.get(URL).data['results'][0]['room'] == {
        'id': group.pk,
        'kind': 'group',
        'name': group.name,
    }

    membership.delete()
    assert authenticated_api_client.put(path).status_code == 404
    assert authenticated_api_client.get(KEYS).data == [{'kind': 'room_message', 'target_id': public.pk}]
    page = authenticated_api_client.get(URL).data
    assert page['count'] == 1
    assert page['results'][0]['content'] == public.content


def test_missing_source_cannot_be_saved(authenticated_api_client):
    for kind in ('post', 'comment', 'direct_message', 'room_message', 'room_comment'):
        assert authenticated_api_client.put(f'{URL}/{kind}/999999').status_code == 404
    assert not SavedItem.objects.exists()


def test_saved_channel_comments_follow_the_source_and_keep_the_parent_link(
    authenticated_api_client, bucky, dmitry, tnb_currency
):
    channel = Room.objects.create(owner=dmitry, kind=Room.Kind.CHANNEL, name='bonsai')
    message = channel.messages.create(sender=dmitry, content='A new tree')
    comment = message.comments.create(sender=bucky, content='Beautiful', price_amount=5, price_currency=tnb_currency)
    path = f'{URL}/room_comment/{comment.pk}'
    for _ in range(2):
        assert authenticated_api_client.put(path).status_code == 204
    assert SavedItem.objects.count() == 1

    comment.content = 'Beautiful tree'
    comment.save()
    saved = authenticated_api_client.get(URL).data['results'][0]
    assert saved['kind'] == 'room_comment'
    assert saved['target_id'] == comment.pk
    assert saved['message_id'] == message.pk
    assert saved['room'] == {'id': channel.pk, 'kind': 'channel', 'name': 'bonsai'}
    assert saved['post_id'] is None
    assert saved['author']['id'] == bucky.pk
    assert saved['content'] == 'Beautiful tree'
    assert saved['price_amount'] == 5
    assert saved['price_currency']['ticker'] == 'TNB'
    assert authenticated_api_client.get(KEYS).data == [{'kind': 'room_comment', 'target_id': comment.pk}]

    message.delete()
    assert authenticated_api_client.get(KEYS).data == []
    assert authenticated_api_client.get(URL).data['count'] == 0


def test_saved_room_comments_recheck_access_for_previews_and_keys(authenticated_api_client, bucky, dmitry):
    group = Room.objects.create(owner=dmitry, kind=Room.Kind.GROUP, name='Private')
    message = group.messages.create(sender=dmitry, content='Private message')
    comment = message.comments.create(sender=dmitry, content='Private reply')
    path = f'{URL}/room_comment/{comment.pk}'
    assert authenticated_api_client.put(path).status_code == 404

    membership = Membership.objects.create(room=group, user=bucky)
    assert authenticated_api_client.put(path).status_code == 204
    assert authenticated_api_client.get(URL).data['results'][0]['content'] == comment.content
    membership.delete()
    assert authenticated_api_client.put(path).status_code == 404
    assert authenticated_api_client.get(KEYS).data == []
    assert authenticated_api_client.get(URL).data['count'] == 0
    # A member can always remove their own private reference after access changes.
    assert authenticated_api_client.delete(path).status_code == 204
    assert not SavedItem.objects.exists()


def test_saved_items_paginate_by_save_order_without_per_item_queries(authenticated_api_client, dmitry):
    posts = [Post.objects.create(owner=dmitry, content=str(i)) for i in range(4)]
    for post in reversed(posts):
        assert authenticated_api_client.put(f'{URL}/post/{post.pk}').status_code == 204
    with CaptureQueriesContext(connection) as first_queries:
        first = authenticated_api_client.get(URL, {'limit': 1}).data
    with CaptureQueriesContext(connection) as remaining_queries:
        remaining = authenticated_api_client.get(URL, {'limit': 3, 'offset': 1}).data

    assert first['count'] == 4
    assert first['next'] and first['previous'] is None
    assert remaining['previous'] and remaining['next'] is None
    assert [item['target_id'] for item in first['results'] + remaining['results']] == [post.pk for post in posts]
    assert len(first_queries) == len(remaining_queries)


@pytest.mark.parametrize('path', [URL, KEYS])
def test_private_saves_are_not_cached(authenticated_api_client, path):
    response = authenticated_api_client.get(path)
    assert 'private' in response['Cache-Control']
    assert 'no-store' in response['Cache-Control']


def test_saved_content_is_not_written_to_debug_log(authenticated_api_client, bucky, settings, caplog):
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, 'thenewboston.general.middleware.LoggingMiddleware']
    conversation = new_conversation(bucky, bucky)
    conversation.save()
    note = conversation.messages.create(sender=bucky, content='Private note to myself')
    with caplog.at_level('DEBUG', logger='thenewboston.general.middleware'):
        assert authenticated_api_client.put(f'{URL}/direct_message/{note.pk}').status_code == 204
        assert authenticated_api_client.get(URL).data['results'][0]['content'] == note.content
        assert len(authenticated_api_client.get(KEYS).data) == 1
    assert note.content not in caplog.text
    assert URL not in caplog.text


def test_target_kind_and_id_must_be_valid(authenticated_api_client):
    for suffix in ('owner/1', 'post/9223372036854775808', 'comment/0'):
        path = f'{URL}/{suffix}'
        assert authenticated_api_client.put(path).status_code == 404
        assert authenticated_api_client.delete(path).status_code == 404
