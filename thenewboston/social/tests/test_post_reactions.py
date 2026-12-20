import json
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from thenewboston.general.enums import NotificationType
from thenewboston.notifications.models import Notification
from thenewboston.social.constants import MAX_REACTION_EMOJIS_PER_POST, MAX_REACTION_NAMES
from thenewboston.social.consumers import FeedConsumer
from thenewboston.social.models import Post, PostReaction
from thenewboston.social.utils.reactions import is_emoji

User = get_user_model()

FIRE = '🔥'
THUMBS_UP = '👍'


def react(client, post, emoji):
    return client.post(f'/api/posts/{post.pk}/react', {'emoji': emoji}, format='json')


def unreact(client, post, emoji):
    return client.post(f'/api/posts/{post.pk}/unreact', {'emoji': emoji}, format='json')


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
        assert json.loads(json.dumps(messages, cls=DjangoJSONEncoder)) == messages
        return response, messages

    return _streamed


@pytest.mark.parametrize(
    'value',
    (
        THUMBS_UP,
        '❤️',
        '❤',
        '👍🏽',
        '👨‍👩‍👧‍👦',
        '❤️‍🔥',
        '🇺🇸',
        '🏴󠁧󠁢󠁥󠁮󠁧󠁿',
        '1️⃣',
        '#⃣',
        '©️',
        '‼️',
        '↔️',
    ),
)
def test_emojis_are_recognized(value):
    assert is_emoji(value)


@pytest.mark.parametrize(
    'value',
    (
        '',
        ' ',
        'a',
        'ok',
        '1',
        '12',
        '#',
        '+',
        '<3',
        ':fire:',
        '\u200d',
        '\ufe0f',
        f'{THUMBS_UP} ',
        f'{THUMBS_UP}a',
        f'a{THUMBS_UP}',
        THUMBS_UP * 17,
        None,
        7,
        [THUMBS_UP],
    ),
)
def test_anything_else_is_not_an_emoji(value):
    assert not is_emoji(value)


@pytest.mark.django_db
class TestPostReactions:
    def test_a_reaction_is_added_once(self, authenticated_api_client, bucky, dmitry):
        post = baker.make(Post, owner=dmitry)

        first = react(authenticated_api_client, post, THUMBS_UP)
        again = react(authenticated_api_client, post, THUMBS_UP)

        expected = [{'emoji': THUMBS_UP, 'count': 1, 'user_ids': [bucky.pk], 'usernames': ['bucky']}]
        assert (first.status_code, again.status_code) == (201, 200)
        assert first.data == again.data == {'reactions': expected}
        assert PostReaction.objects.count() == 1

    def test_reactions_are_grouped_by_emoji_in_the_order_the_emojis_were_first_used(
        self, authenticated_api_client, bucky, dmitry
    ):
        post = baker.make(Post, owner=dmitry)
        baker.make(PostReaction, post=post, user=dmitry, emoji=FIRE)
        baker.make(PostReaction, post=post, user=dmitry, emoji=THUMBS_UP)

        response = react(authenticated_api_client, post, FIRE)

        assert response.data['reactions'] == [
            {'emoji': FIRE, 'count': 2, 'user_ids': [dmitry.pk, bucky.pk], 'usernames': ['dmitry', 'bucky']},
            {'emoji': THUMBS_UP, 'count': 1, 'user_ids': [dmitry.pk], 'usernames': ['dmitry']},
        ]

    def test_one_user_can_react_with_several_emojis(self, authenticated_api_client, bucky, dmitry):
        post = baker.make(Post, owner=dmitry)

        react(authenticated_api_client, post, FIRE)
        response = react(authenticated_api_client, post, THUMBS_UP)

        assert [group['emoji'] for group in response.data['reactions']] == [FIRE, THUMBS_UP]

    def test_only_some_of_the_users_behind_an_emoji_are_named(self, authenticated_api_client, dmitry):
        post = baker.make(Post, owner=dmitry)
        users = baker.make(User, _quantity=MAX_REACTION_NAMES + 3)
        for user in users:
            baker.make(PostReaction, post=post, user=user, emoji=FIRE)

        (group,) = authenticated_api_client.get(f'/api/posts/{post.pk}').data['reactions']

        assert group['count'] == len(users)
        assert sorted(group['user_ids']) == sorted(user.pk for user in users)
        assert len(group['usernames']) == MAX_REACTION_NAMES

    def test_a_reaction_is_taken_back(self, authenticated_api_client, bucky, dmitry):
        post = baker.make(Post, owner=dmitry)
        baker.make(PostReaction, post=post, user=dmitry, emoji=FIRE)
        react(authenticated_api_client, post, FIRE)
        react(authenticated_api_client, post, THUMBS_UP)

        response = unreact(authenticated_api_client, post, FIRE)
        again = unreact(authenticated_api_client, post, FIRE)

        assert response.status_code == again.status_code == 200
        assert response.data == again.data
        assert [(group['emoji'], group['user_ids']) for group in response.data['reactions']] == [
            (FIRE, [dmitry.pk]),
            (THUMBS_UP, [bucky.pk]),
        ]

    @pytest.mark.parametrize('emoji', ('', 'nice', '<script>', THUMBS_UP * 17, None, 5))
    def test_what_is_not_an_emoji_is_refused(self, authenticated_api_client, dmitry, emoji):
        post = baker.make(Post, owner=dmitry)

        for request in (react, unreact):
            response = request(authenticated_api_client, post, emoji)
            assert response.status_code == 400
            assert response.json() == {'emoji': [{'message': 'Choose one emoji.', 'code': 'invalid'}]}

        assert not PostReaction.objects.exists()

    def test_the_emoji_must_be_given(self, authenticated_api_client, dmitry):
        post = baker.make(Post, owner=dmitry)

        assert authenticated_api_client.post(f'/api/posts/{post.pk}/react').status_code == 400

    def test_space_around_the_emoji_is_ignored(self, authenticated_api_client, dmitry):
        post = baker.make(Post, owner=dmitry)

        response = react(authenticated_api_client, post, f' {FIRE}\n')

        assert response.status_code == 201
        assert PostReaction.objects.get().emoji == FIRE

    def test_a_post_holds_a_limited_number_of_different_emojis(self, authenticated_api_client, bucky, dmitry):
        post = baker.make(Post, owner=dmitry)
        emojis = [chr(0x1F600 + index) for index in range(MAX_REACTION_EMOJIS_PER_POST)]
        for emoji in emojis:
            baker.make(PostReaction, post=post, user=dmitry, emoji=emoji)

        one_more = react(authenticated_api_client, post, FIRE)
        one_of_them = react(authenticated_api_client, post, emojis[0])

        assert one_more.status_code == 400
        assert one_more.json() == {
            'emoji': [{'message': 'A post can have 20 different reactions at most.', 'code': 'invalid'}]
        }
        assert one_of_them.status_code == 201
        assert list(PostReaction.objects.filter(user=bucky).values_list('emoji', flat=True)) == [emojis[0]]

    def test_signed_out_visitors_cannot_react(self, api_client, dmitry):
        post = baker.make(Post, owner=dmitry)

        assert react(api_client, post, FIRE).status_code == 401
        assert unreact(api_client, post, FIRE).status_code == 401

    def test_a_post_that_does_not_exist_cannot_be_reacted_to(self, authenticated_api_client):
        assert react(authenticated_api_client, Post(pk=404), FIRE).status_code == 404

    def test_posts_come_with_their_reactions_for_everyone(self, api_client, authenticated_api_client, bucky, dmitry):
        post = baker.make(Post, owner=dmitry)
        plain = baker.make(Post, owner=dmitry)
        baker.make(PostReaction, post=post, user=bucky, emoji=FIRE)
        expected = [{'emoji': FIRE, 'count': 1, 'user_ids': [bucky.pk], 'usernames': ['bucky']}]

        for client in (api_client, authenticated_api_client):
            listed = {row['id']: row['reactions'] for row in client.get('/api/posts').data['results']}
            assert listed == {post.pk: expected, plain.pk: []}
            assert client.get(f'/api/posts/{post.pk}').data['reactions'] == expected

    def test_reactions_do_not_add_queries_per_post(self, authenticated_api_client, dmitry):
        def count_queries():
            with CaptureQueriesContext(connection) as queries:
                assert authenticated_api_client.get('/api/posts?page_size=20').status_code == 200
            return len(queries)

        def make_post():
            post = baker.make(Post, owner=dmitry)
            for user in baker.make(User, _quantity=3):
                baker.make(PostReaction, post=post, user=user, emoji=FIRE)

        make_post()
        single_count = count_queries()
        for _ in range(6):
            make_post()

        assert count_queries() == single_count

    def test_reactions_go_with_their_post_and_their_user(self, bucky, dmitry):
        post = baker.make(Post, owner=dmitry)
        other = baker.make(Post, owner=dmitry)
        baker.make(PostReaction, post=post, user=bucky, emoji=FIRE)
        baker.make(PostReaction, post=other, user=bucky, emoji=FIRE)
        baker.make(PostReaction, post=other, user=dmitry, emoji=FIRE)

        post.delete()
        assert PostReaction.objects.count() == 2

        bucky.delete()
        assert [reaction.user_id for reaction in PostReaction.objects.all()] == [dmitry.pk]


@pytest.mark.django_db
class TestPostReactionStream:
    def test_reactions_are_announced_as_everyone_may_see_them(self, authenticated_api_client, bucky, dmitry, streamed):
        post = baker.make(Post, owner=dmitry)
        baker.make(PostReaction, post=post, user=dmitry, emoji=FIRE)

        response, added = streamed(lambda: react(authenticated_api_client, post, FIRE))
        _, removed = streamed(lambda: unreact(authenticated_api_client, post, FIRE))

        assert added == [{'type': 'update.post_reactions', 'post_id': post.pk, 'reactions': response.data['reactions']}]
        assert removed == [
            {
                'type': 'update.post_reactions',
                'post_id': post.pk,
                'reactions': [{'emoji': FIRE, 'count': 1, 'user_ids': [dmitry.pk], 'usernames': ['dmitry']}],
            }
        ]

    def test_nothing_is_announced_when_nothing_changed(self, authenticated_api_client, bucky, dmitry, streamed):
        post = baker.make(Post, owner=dmitry)
        baker.make(PostReaction, post=post, user=bucky, emoji=FIRE)

        _, added = streamed(lambda: react(authenticated_api_client, post, FIRE))
        _, removed = streamed(lambda: unreact(authenticated_api_client, post, THUMBS_UP))

        assert added == removed == []

    def test_reactions_to_transfers_stay_out_of_the_stream(self, authenticated_api_client, bucky, dmitry, streamed):
        transfer = baker.make(Post, owner=dmitry, recipient=bucky, content='Coins')

        response, messages = streamed(lambda: react(authenticated_api_client, transfer, FIRE))

        assert response.status_code == 201
        assert messages == []

    def test_a_new_post_is_announced_with_its_empty_reactions(self, authenticated_api_client, streamed):
        _, (message,) = streamed(lambda: authenticated_api_client.post('/api/posts', {'content': 'Hello'}))

        assert message['post']['reactions'] == []


@pytest.mark.django_db
class TestPostReactionNotifications:
    @pytest.fixture(autouse=True)
    def stream(self):
        with patch('thenewboston.notifications.consumers.NotificationConsumer.stream_notification') as stream:
            yield stream

    def test_the_author_is_told_about_the_first_reaction_of_a_user(
        self, authenticated_api_client, bucky, dmitry, stream, django_capture_on_commit_callbacks
    ):
        post = baker.make(Post, owner=dmitry, content='Keep building')

        with django_capture_on_commit_callbacks(execute=True):
            react(authenticated_api_client, post, FIRE)

        notification = Notification.objects.get()
        assert notification.owner == dmitry
        assert notification.payload['notification_type'] == NotificationType.POST_REACTION.value
        assert notification.payload['emoji'] == FIRE
        assert notification.payload['post_id'] == post.pk
        assert notification.payload['post_preview'] == 'Keep building'
        assert notification.payload['reactor']['id'] == bucky.pk
        assert notification.payload['reactor']['username'] == 'bucky'
        stream.assert_called_once()

    def test_more_emojis_and_an_emoji_that_comes_back_do_not_tell_again(self, authenticated_api_client, dmitry):
        post = baker.make(Post, owner=dmitry)

        react(authenticated_api_client, post, FIRE)
        react(authenticated_api_client, post, THUMBS_UP)
        unreact(authenticated_api_client, post, FIRE)
        unreact(authenticated_api_client, post, THUMBS_UP)
        react(authenticated_api_client, post, FIRE)

        assert Notification.objects.count() == 1

    def test_each_user_who_reacts_is_announced(self, api_client, authenticated_api_client, dmitry):
        post = baker.make(Post, owner=dmitry)
        other = baker.make(User)
        api_client.force_authenticate(other)

        react(authenticated_api_client, post, FIRE)
        react(api_client, post, FIRE)

        assert Notification.objects.filter(owner=dmitry).count() == 2

    def test_reacting_to_your_own_post_tells_nobody(self, authenticated_api_client, bucky):
        post = baker.make(Post, owner=bucky)

        react(authenticated_api_client, post, FIRE)

        assert not Notification.objects.exists()

    def test_the_notification_goes_when_the_post_is_deleted(self, authenticated_api_client, dmitry):
        post = baker.make(Post, owner=dmitry)
        react(authenticated_api_client, post, FIRE)

        post.delete()

        assert not Notification.objects.exists()
