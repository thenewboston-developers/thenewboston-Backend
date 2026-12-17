import json
from unittest.mock import patch

import pytest
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.core.serializers.json import DjangoJSONEncoder
from model_bakery import baker

from thenewboston.project.asgi import application
from thenewboston.social.consumers import FeedConsumer
from thenewboston.social.models import Comment, Post, PostLike


@pytest.fixture(autouse=True)
def in_memory_channel_layer(settings):
    settings.CHANNEL_LAYERS = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}


@pytest.fixture
def streamed(django_capture_on_commit_callbacks):
    """Returns a function that makes a request and gives its response with the messages that went out on commit."""

    def _streamed(request):
        with patch.object(FeedConsumer, 'stream') as stream, django_capture_on_commit_callbacks(execute=True):
            response = request()
            stream.assert_not_called()
        messages = [call.args[0] for call in stream.call_args_list]
        # What cannot be encoded would only fail once it reaches the channel layer
        assert json.loads(json.dumps(messages, cls=DjangoJSONEncoder))
        return response, messages

    return _streamed


@pytest.mark.django_db
def test_a_new_post_is_announced_as_everyone_may_see_it(authenticated_api_client, streamed):
    response, (message,) = streamed(lambda: authenticated_api_client.post('/api/posts', {'content': 'Hello'}))

    assert message['type'] == 'create.post'
    assert message['post'] == {key: value for key, value in response.data.items() if key != 'is_liked'}


@pytest.mark.django_db
def test_an_edited_post_is_announced_without_what_only_its_author_sees(authenticated_api_client, bucky, streamed):
    post = baker.make(Post, owner=bucky, content='Before')
    baker.make(PostLike, post=post, user=bucky)

    response, (message,) = streamed(
        lambda: authenticated_api_client.patch(f'/api/posts/{post.pk}', {'content': 'After'}, format='json')
    )

    assert response.data['is_liked'] is True
    assert message['type'] == 'update.post'
    assert message['post']['content'] == 'After'
    assert 'is_liked' not in message['post']


@pytest.mark.django_db
def test_a_deleted_post_is_announced_once_whatever_goes_with_it(authenticated_api_client, bucky, dmitry, streamed):
    post = baker.make(Post, owner=bucky)
    baker.make(Comment, post=post, owner=dmitry, _quantity=2)

    _, messages = streamed(lambda: authenticated_api_client.delete(f'/api/posts/{post.pk}'))

    assert messages == [{'type': 'delete.post', 'post_id': post.pk}]


@pytest.mark.django_db
def test_comments_are_announced_when_written_edited_and_deleted(authenticated_api_client, dmitry, streamed):
    post = baker.make(Post, owner=dmitry)

    with patch('thenewboston.social.views.comment.NotificationConsumer.stream_notification'):
        response, created = streamed(
            lambda: authenticated_api_client.post('/api/comments', {'content': 'First', 'post': post.pk})
        )
    url = f'/api/comments/{response.data["id"]}'
    edited_response, edited = streamed(lambda: authenticated_api_client.patch(url, {'content': 'Second'}))
    _, deleted = streamed(lambda: authenticated_api_client.delete(url))

    assert created == [{'type': 'create.comment', 'comment': response.data}]
    assert edited == [{'type': 'update.comment', 'comment': edited_response.data}]
    assert edited_response.data['content'] == 'Second'
    assert deleted == [{'type': 'delete.comment', 'comment_id': response.data['id'], 'post_id': post.pk}]


@pytest.mark.django_db
def test_likes_are_announced_with_the_new_total(authenticated_api_client, bucky, streamed):
    post = baker.make(Post, owner=bucky)
    baker.make(PostLike, post=post, user=baker.make('users.User'))
    details = {'type': 'update.post_likes', 'post_id': post.pk, 'user_id': bucky.pk}

    _, liked = streamed(lambda: authenticated_api_client.post(f'/api/posts/{post.pk}/like'))
    _, unliked = streamed(lambda: authenticated_api_client.post(f'/api/posts/{post.pk}/unlike'))

    assert liked == [{**details, 'is_liked': True, 'like_count': 2}]
    assert unliked == [{**details, 'is_liked': False, 'like_count': 1}]


@pytest.mark.django_db
def test_transfers_stay_out_of_the_stream(authenticated_api_client, bucky, dmitry, django_capture_on_commit_callbacks):
    transfer = baker.make(Post, owner=bucky, recipient=dmitry, content='Coins')

    with patch.object(FeedConsumer, 'stream') as stream, django_capture_on_commit_callbacks(execute=True):
        url = f'/api/posts/{transfer.pk}'
        assert authenticated_api_client.patch(url, {'content': 'Edited'}, format='json').status_code == 200
        assert authenticated_api_client.post(f'{url}/like').status_code == 201
        comment = authenticated_api_client.post('/api/comments', {'content': 'Enjoy', 'post': transfer.pk})
        assert comment.status_code == 201
        assert authenticated_api_client.delete(url).status_code == 204

    stream.assert_not_called()


@pytest.mark.django_db
def test_a_post_is_saved_even_when_it_cannot_be_announced(authenticated_api_client, django_capture_on_commit_callbacks):
    with (
        patch.object(FeedConsumer, 'stream', side_effect=ConnectionError),
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = authenticated_api_client.post('/api/posts', {'content': 'Hello'})

    assert response.status_code == 201
    assert Post.objects.get().content == 'Hello'


@pytest.mark.asyncio
async def test_anyone_can_follow_the_feed_and_nobody_can_write_to_it():
    visitor = WebsocketCommunicator(application, '/ws/feed')
    is_connected, _ = await visitor.connect()
    assert is_connected

    await visitor.send_to(text_data='not json')
    await visitor.send_json_to({'type': 'feed.message', 'message': {'type': 'create.post'}})
    assert await visitor.receive_nothing()

    message = {'type': 'delete.post', 'post_id': 7}
    await get_channel_layer().group_send(FeedConsumer.GROUP_NAME, {'type': 'feed.message', 'message': message})
    assert await visitor.receive_json_from() == message
    await visitor.disconnect()
