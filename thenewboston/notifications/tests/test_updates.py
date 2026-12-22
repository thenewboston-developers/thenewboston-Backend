import pytest
from model_bakery import baker

from thenewboston.chess.models import ChessMatch
from thenewboston.notifications.models import Notification
from thenewboston.notifications.updates import PAGE_SIZE
from thenewboston.social.models import Comment, Post

pytestmark = pytest.mark.django_db
URL = '/api/notifications/whats-new'


def test_private_and_empty(api_client, authenticated_api_client):
    assert api_client.get(URL).status_code in (401, 403)
    response = authenticated_api_client.get(URL)
    assert response.status_code == 200
    assert response['Cache-Control'] == 'private, no-store'
    assert response.json() == {'count': 0, 'results': []}
    for invalid in ('-1', 'bad', '999999999999999999999'):
        assert authenticated_api_client.get(URL, {'offset': invalid}).status_code == 400


def test_orders_live_actions_without_marking_replies_read(authenticated_api_client, bucky):
    rival = baker.make('users.User', username='maya')
    previous = ChessMatch.objects.create(host=rival, guest=bucky, host_side='white', mode='human', status='finished')
    rematch = ChessMatch.objects.create(host=rival, guest=bucky, host_side='black', mode='human', rematch_of=previous)
    invite = ChessMatch.objects.create(host=rival, guest=bucky, host_side='white', mode='human')
    turn = ChessMatch.objects.create(
        host=rival, guest=bucky, host_side='black', mode='human', status='active', active_side='white'
    )
    # A fresh solo game must not hide a waiting player or the conversation.
    solo = ChessMatch.objects.create(
        host=bucky, host_side='white', mode='computer', status='active', active_side='white'
    )
    post = Post.objects.create(owner=bucky, content='Play again?')
    comment = Comment.objects.create(owner=rival, post=post, content='Definitely!')
    notification = Notification.objects.create(
        owner=bucky,
        payload={'notification_type': 'POST_COMMENT', 'post_id': post.pk, 'comment': {'id': comment.pk}},
    )
    response = authenticated_api_client.get(URL).json()
    assert response['count'] == 5
    assert [(row['kind'], row['id']) for row in response['results']] == [
        ('turn', turn.pk),
        ('rematch', rematch.pk),
        ('invite', invite.pk),
        ('reply', notification.pk),
        ('turn', solo.pk),
    ]
    assert response['results'][0]['opponent'] == 'maya'
    reply = response['results'][3]
    assert (reply['post_id'], reply['comment_id'], reply['preview']) == (post.pk, comment.pk, 'Definitely!')
    notification.refresh_from_db()
    assert not notification.is_read

    authenticated_api_client.patch(f'/api/notifications/{notification.pk}', {'is_read': True}, format='json')
    turn.active_side = 'black'
    turn.save()
    assert authenticated_api_client.get(URL).json()['count'] == 3


def test_pages_span_games_replies_and_solo_matches(authenticated_api_client, bucky):
    player = baker.make('users.User')
    ChessMatch.objects.create(host=player, guest=bucky, host_side='white', mode='human')
    post = Post.objects.create(owner=bucky, content='Who is playing?')
    replies = []
    for index in range(PAGE_SIZE):
        comment = Comment.objects.create(owner=player, post=post, content=f'Reply {index}')
        replies.append(
            Notification.objects.create(
                owner=bucky,
                payload={'notification_type': 'POST_COMMENT', 'post_id': post.pk, 'comment': {'id': comment.pk}},
            )
        )
    for _ in range(2):
        ChessMatch.objects.create(host=bucky, host_side='white', mode='computer', status='active', active_side='white')

    first = authenticated_api_client.get(URL).json()
    assert first['count'] == PAGE_SIZE + 3
    assert len(first['results']) == PAGE_SIZE
    assert first['results'][0]['kind'] == 'invite'
    second = authenticated_api_client.get(URL, {'offset': PAGE_SIZE}).json()
    assert [row['kind'] for row in second['results']] == ['reply', 'turn', 'turn']
    combined = first['results'] + second['results']
    assert [row['id'] for row in combined if row['kind'] == 'reply'] == [reply.pk for reply in reversed(replies)]
    assert authenticated_api_client.get(URL, {'offset': PAGE_SIZE + 2}).json()['results'] == combined[-1:]
    assert authenticated_api_client.get(URL, {'offset': PAGE_SIZE + 3}).json()['results'] == []
