import pytest

from thenewboston.chat_rooms.models import Room
from thenewboston.chat_rooms.serializers import RoomSerializer
from thenewboston.chat_rooms.services import room_summaries
from thenewboston.direct_messages.models import Conversation, DirectMessageBlock
from thenewboston.social.models import Post

pytestmark = pytest.mark.django_db

URL = '/api/rooms'
POST_OPTIONS = f'{URL}/post-options'


def room_ids(response):
    return {room['id'] for room in response.data['results']}


def member_ids(response):
    return {member['id'] for member in response.data['members']}


def test_visitors_can_browse_public_channels_and_read_history(api_client, bucky, channel, group):
    art = Room.objects.create(kind=Room.Kind.CHANNEL, name='art')
    first = channel.messages.create(sender=bucky, content='First')
    latest = channel.messages.create(sender=bucky, content='Latest')
    group.messages.create(sender=bucky, content='Private')

    directory = f'{URL}/channels'
    assert room_ids(api_client.get(directory)) == {art.pk, channel.pk}
    assert room_ids(api_client.get(directory, {'q': '#City'})) == {channel.pk}
    page = api_client.get(directory, {'page_size': 1, 'page': 2})
    assert room_ids(page) == {channel.pk}

    path = f'{URL}/{channel.pk}'
    detail = api_client.get(path)
    assert detail.data == page.data['results'][0] | {
        'moderators': [
            {'avatar': None, 'avatar_thumbnail': None, 'id': bucky.pk, 'role': 'owner', 'username': 'bucky'}
        ],
        'open_report_count': 0,
        'restriction': None,
        'viewer_role': None,
    }
    assert detail.data['is_member'] is False
    assert detail.data['has_unread'] is False
    assert detail.data['member_count'] == 1
    recent = api_client.get(f'{path}/messages', {'limit': 1})
    assert recent.data['has_more'] is True
    assert recent.data['results'][0]['id'] == latest.pk
    older = api_client.get(f'{path}/messages', {'before': latest.pk})
    assert [row['id'] for row in older.data['results']] == [first.pk]


def test_visitors_cannot_discover_or_read_private_groups(api_client, group, bucky):
    group.messages.create(sender=bucky, content='Private')
    assert room_ids(api_client.get(f'{URL}/channels', {'q': group.name})) == set()
    assert api_client.get(f'{URL}/{group.pk}').status_code == 404
    assert api_client.get(f'{URL}/{group.pk}/messages').status_code == 404


def test_personal_room_lists_and_writes_require_sign_in(api_client, channel, bucky):
    path = f'{URL}/{channel.pk}'
    message = channel.messages.create(sender=bucky, content='Public')
    assert api_client.get(URL).status_code == 401
    assert api_client.get(POST_OPTIONS).status_code == 401
    assert api_client.post(URL, {'kind': 'channel', 'name': 'games'}).status_code == 401
    assert api_client.post(f'{path}/join').status_code == 401
    assert api_client.post(f'{path}/leave').status_code == 401
    assert api_client.post(f'{path}/read', {'message_id': message.pk}).status_code == 401
    assert api_client.post(f'{path}/messages', {'content': 'New'}).status_code == 401
    assert api_client.patch(f'{path}/messages/{message.pk}', {'content': 'Edited'}).status_code == 401
    assert api_client.delete(f'{path}/messages/{message.pk}').status_code == 401


def test_first_post_defaults_to_general_and_offers_only_joined_channels(
    authenticated_api_client, bucky, channel, group, outsider_client
):
    art = Room.objects.create(kind=Room.Kind.CHANNEL, name='art', owner=bucky)
    art.memberships.create(user=bucky)
    Room.objects.create(kind=Room.Kind.CHANNEL, name='games')

    assert authenticated_api_client.get(POST_OPTIONS).data == {
        'channels': [{'id': art.pk, 'name': 'art'}, {'id': channel.pk, 'name': channel.name}],
        'last_channel_id': None,
    }
    assert outsider_client.get(POST_OPTIONS).data == {'channels': [], 'last_channel_id': None}


def test_default_follows_the_members_last_public_post_across_channels_and_general(
    authenticated_api_client, bucky, dmitry, channel, group
):
    general = Post.objects.create(owner=bucky, content='Earlier')
    message = channel.messages.create(sender=bucky, content='Hello city')
    general.content = 'Edited later'
    general.save()
    group.messages.create(sender=bucky, content='Private')
    notes = Conversation.objects.create(user_one=bucky, user_two=bucky, initiator=bucky)
    notes.messages.create(sender=bucky, content='Saved')
    Post.objects.create(owner=bucky, recipient=dmitry, price_amount=5, content='Transfer')
    Post.objects.create(owner=dmitry, content='Another member')
    assert authenticated_api_client.get(POST_OPTIONS).data['last_channel_id'] == channel.pk

    Post.objects.create(owner=bucky, content='Back in general')
    message.content = 'Edited later'
    message.save()
    assert authenticated_api_client.get(POST_OPTIONS).data['last_channel_id'] is None


def test_leaving_last_channel_falls_back_to_general_instead_of_an_earlier_channel(
    authenticated_api_client, bucky, channel, dmitry
):
    channel.messages.create(sender=bucky, content='First')
    latest = Room.objects.create(kind=Room.Kind.CHANNEL, name='games', owner=bucky)
    latest.memberships.create(user=bucky)
    latest.messages.create(sender=bucky, content='Latest')
    channel.memberships.create(user=dmitry)
    channel.messages.create(sender=dmitry, content='Someone else')
    assert authenticated_api_client.get(POST_OPTIONS).data['last_channel_id'] == latest.pk

    assert authenticated_api_client.post(f'{URL}/{latest.pk}/leave').status_code == 204
    assert authenticated_api_client.get(POST_OPTIONS).data == {
        'channels': [{'id': channel.pk, 'name': channel.name}],
        'last_channel_id': None,
    }


def test_creator_and_selected_members_share_a_private_group(
    authenticated_api_client, bucky, dmitry, dmitry_client, outsider_client
):
    params = {'kind': 'group', 'name': '  New York  ', 'member_ids': [dmitry.pk]}
    created = authenticated_api_client.post(URL, params)

    assert created.status_code == 201
    room_id = created.data['id']
    assert created.data['name'] == 'New York'
    assert created.data['owner'] == bucky.pk
    assert created.data['member_count'] == 2
    assert created.data['is_member'] is True
    assert created.data['has_unread'] is False
    assert member_ids(created) == {bucky.pk, dmitry.pk}
    assert member_ids(dmitry_client.get(f'{URL}/{room_id}')) == {bucky.pk, dmitry.pk}
    assert room_ids(authenticated_api_client.get(URL)) == room_ids(dmitry_client.get(URL)) == {room_id}
    assert room_ids(outsider_client.get(URL)) == set()
    # Similar groups belonging to other members cannot be enumerated by guessing a name.
    assert authenticated_api_client.post(URL, params).status_code == 201


def test_nonmembers_cannot_discover_or_join_a_private_group(group, outsider_client, bucky):
    path = f'{URL}/{group.pk}'
    assert room_ids(outsider_client.get(f'{URL}/channels', {'q': group.name})) == set()
    assert outsider_client.get(path).status_code == 404
    refused = outsider_client.post(f'{path}/join')
    assert refused.status_code == 404
    assert refused.json() == outsider_client.post(f'{URL}/{group.pk + 100}/join').json()
    assert outsider_client.post(f'{path}/members', {'member_ids': [bucky.pk]}).status_code == 404
    assert outsider_client.delete(f'{path}/members/{bucky.pk}').status_code == 404


def test_only_the_group_owner_can_add_or_remove_members(
    authenticated_api_client, bucky, dmitry, dmitry_client, group, outsider, outsider_client
):
    path = f'{URL}/{group.pk}'
    invite = {'member_ids': [outsider.pk]}
    assert dmitry_client.post(f'{path}/members', invite).status_code == 403
    assert dmitry_client.delete(f'{path}/members/{bucky.pk}').status_code == 403
    assert authenticated_api_client.delete(f'{path}/members/{bucky.pk}').status_code == 400
    assert authenticated_api_client.post(f'{path}/messages', {'content': 'Before'}).status_code == 201

    added = authenticated_api_client.post(f'{path}/members', invite)
    assert added.status_code == 200
    assert member_ids(added) == {bucky.pk, dmitry.pk, outsider.pk}
    assert outsider_client.get(f'{path}/messages').data['results'][0]['content'] == 'Before'
    assert authenticated_api_client.delete(f'{path}/members/{outsider.pk}').status_code == 204
    assert member_ids(dmitry_client.get(path)) == {bucky.pk, dmitry.pk}
    assert room_ids(outsider_client.get(URL)) == set()
    assert outsider_client.get(f'{path}/messages').status_code == 404
    assert outsider_client.post(f'{path}/messages', {'content': 'After'}).status_code == 404


def test_group_owner_can_leave_without_disbanding_the_group(
    authenticated_api_client, group, dmitry, dmitry_client, outsider, outsider_client
):
    path = f'{URL}/{group.pk}'
    authenticated_api_client.post(f'{path}/members', {'member_ids': [outsider.pk]})

    assert authenticated_api_client.post(f'{path}/leave').status_code == 204
    assert authenticated_api_client.get(path).status_code == 404
    assert outsider_client.get(path).data['owner'] == dmitry.pk
    assert outsider_client.post(f'{path}/leave').status_code == 204
    assert member_ids(dmitry_client.get(path)) == {dmitry.pk}
    assert dmitry_client.post(f'{path}/leave').status_code == 204
    assert not Room.objects.filter(pk=group.pk).exists()


@pytest.mark.parametrize('reverse', (False, True))
def test_direct_message_blocks_prevent_invites_in_either_direction(
    authenticated_api_client, bucky, dmitry, group, outsider, reverse
):
    first, second = (outsider, dmitry) if reverse else (dmitry, outsider)
    DirectMessageBlock.objects.create(blocker=first, blocked=second)
    path = f'{URL}/{group.pk}'
    response = authenticated_api_client.post(f'{path}/members', {'member_ids': [outsider.pk]})
    assert response.status_code == 403
    assert member_ids(authenticated_api_client.get(path)) == {bucky.pk, dmitry.pk}

    params = {'kind': 'group', 'name': 'Friends', 'member_ids': [dmitry.pk, outsider.pk]}
    assert authenticated_api_client.post(URL, params).status_code == 403
    assert room_ids(authenticated_api_client.get(URL)) == {group.pk}


def test_group_requires_other_active_members_and_valid_name(authenticated_api_client, bucky, dmitry, outsider):
    outsider.is_active = False
    outsider.save(update_fields=['is_active'])
    params = {'kind': 'group', 'name': 'Team', 'member_ids': [dmitry.pk]}
    for bad_input in (
        {'name': ' '},
        {'name': 'x' * 61},
        {'member_ids': []},
        {'member_ids': [bucky.pk]},
        {'member_ids': [dmitry.pk, outsider.pk]},
        {'member_ids': [dmitry.pk, outsider.pk + 10000]},
        {'kind': 'other'},
        {'kind': 'channel', 'name': 'team'},
    ):
        assert authenticated_api_client.post(URL, params | bad_input).status_code == 400
    assert not Room.objects.exists()


def test_group_size_includes_owner_and_existing_members(authenticated_api_client, django_user_model):
    users = django_user_model.objects.bulk_create([django_user_model(username=f'member{i}') for i in range(50)])
    ids = [user.pk for user in users]
    params = {'kind': 'group', 'name': 'Friends'}
    assert authenticated_api_client.post(URL, params | {'member_ids': ids}).status_code == 400
    created = authenticated_api_client.post(URL, params | {'member_ids': ids[:-1]})
    assert created.data['member_count'] == 50
    path = f'{URL}/{created.data["id"]}/members'
    assert authenticated_api_client.post(path, {'member_ids': [ids[-1]]}).status_code == 400


def test_channel_directory_only_shows_channels_and_separates_joined_rooms(
    authenticated_api_client, bucky, channel, group, outsider_client
):
    created = authenticated_api_client.post(URL, {'kind': 'channel', 'name': 'city-games'})
    assert created.status_code == 201
    assert created.data['is_member'] is True
    assert created.data['owner'] == bucky.pk
    assert room_ids(authenticated_api_client.get(URL)) == {channel.pk, group.pk, created.data['id']}

    directory = f'{URL}/channels'
    first = outsider_client.get(directory, {'page_size': 1})
    second = outsider_client.get(directory, {'page_size': 1, 'page': 2})
    assert first.data['next']
    assert second.data['next'] is None
    assert room_ids(first) | room_ids(second) == {channel.pk, created.data['id']}
    assert room_ids(outsider_client.get(directory, {'q': 'GAMES'})) == {created.data['id']}
    assert room_ids(outsider_client.get(URL)) == set()


@pytest.mark.parametrize('name', ('general', 'city', 'a', 'A-B', '-abc', 'abc-', 'a b', '#abc', 'a_b', 'x' * 41))
def test_channel_names_are_unique_lowercase_slugs_with_general_reserved(channel, outsider_client, name):
    assert outsider_client.post(URL, {'kind': 'channel', 'name': name}).status_code == 400
    assert room_ids(outsider_client.get(URL)) == set()


def test_channels_can_be_previewed_joined_and_left(authenticated_api_client, channel, outsider, outsider_client):
    path = f'{URL}/{channel.pk}'
    authenticated_api_client.post(f'{path}/messages', {'content': 'Hello'})
    assert outsider_client.get(path).data['is_member'] is False
    assert outsider_client.get(f'{path}/messages').data['results'][0]['content'] == 'Hello'
    assert outsider_client.post(f'{path}/messages', {'content': 'Hi'}).status_code == 403
    assert authenticated_api_client.post(f'{path}/leave').status_code == 204

    joined = outsider_client.post(f'{path}/join')
    assert joined.status_code == 200
    assert joined.data['owner'] == outsider.pk
    assert joined.data['member_count'] == 1
    assert joined.data['is_member'] is True
    assert room_ids(outsider_client.get(URL)) == {channel.pk}
    assert outsider_client.get(f'{path}/messages').data['results'][0]['content'] == 'Hello'
    assert outsider_client.post(f'{path}/messages', {'content': 'Hi'}).status_code == 201
    assert outsider_client.post(f'{path}/leave').status_code == 204
    assert outsider_client.post(f'{path}/messages', {'content': 'Bye'}).status_code == 403
    assert room_ids(outsider_client.get(URL)) == set()


def test_room_list_includes_per_member_state_in_one_query(bucky, dmitry, group, channel, django_assert_num_queries):
    group.messages.create(sender=dmitry, content='A new message')
    with django_assert_num_queries(1):
        rows = RoomSerializer(room_summaries(bucky).filter(is_member=True), many=True).data
    assert {row['id']: (row['has_unread'], row['member_count']) for row in rows} == {
        group.pk: (True, 2),
        channel.pk: (False, 1),
    }
