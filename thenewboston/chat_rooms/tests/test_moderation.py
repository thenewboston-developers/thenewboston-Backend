from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from model_bakery import baker
from rest_framework.test import APIClient

from thenewboston.chat_rooms.models import Membership, MessageReport, ModerationAction, Room, RoomRestriction
from thenewboston.direct_messages.consumers import DirectMessageConsumer

pytestmark = pytest.mark.django_db

HOUR = 3600


def url(room, *parts):
    return '/'.join([f'/api/rooms/{room.pk}', *map(str, parts)])


def join(room, user, role=Membership.Role.MEMBER):
    return Membership.objects.create(room=room, user=user, role=role)


def actions(room):
    return list(room.moderation_actions.order_by('pk').values_list('kind', 'moderator__username', 'target__username'))


def restrict(client, room, user, kind='mute', duration=HOUR, reason=''):
    data = {'user_id': user.pk, 'kind': kind, 'duration': duration, 'reason': reason}
    return client.post(url(room, 'restrictions'), data)


@pytest.fixture
def staff_client(db):
    client = APIClient()
    client.force_authenticate(baker.make('users.User', username='staff', is_staff=True))
    return client


def test_room_says_who_moderates_it_and_what_the_viewer_is(
    api_client, authenticated_api_client, bucky, dmitry, dmitry_client, channel, group, staff_client
):
    path = url(channel)
    owner = {'avatar': None, 'avatar_thumbnail': None, 'id': bucky.pk, 'role': 'owner', 'username': 'bucky'}

    for client, role in ((api_client, None), (dmitry_client, None), (authenticated_api_client, 'owner')):
        detail = client.get(path).data
        assert detail['viewer_role'] == role
        assert detail['moderators'] == [owner]
        assert detail['restriction'] is None
        assert detail['open_report_count'] == 0

    membership = join(channel, dmitry)
    assert dmitry_client.get(path).data['viewer_role'] == 'member'
    membership.role = Membership.Role.MODERATOR
    membership.save()
    detail = dmitry_client.get(path).data
    assert detail['viewer_role'] == 'moderator'
    assert [(user['username'], user['role']) for user in detail['moderators']] == [
        ('bucky', 'owner'),
        ('dmitry', 'moderator'),
    ]
    assert staff_client.get(path).data['viewer_role'] == 'staff'

    # A private group has an owner and members, and nothing of what a channel is moderated with
    detail = authenticated_api_client.get(url(group)).data
    assert detail['viewer_role'] == 'owner'
    assert dmitry_client.get(url(group)).data['viewer_role'] == 'member'
    assert not {'moderators', 'open_report_count', 'restriction'} & detail.keys()


def test_only_the_owner_appoints_moderators(
    authenticated_api_client, dmitry, dmitry_client, outsider, outsider_client, channel
):
    path = url(channel, 'moderators', dmitry.pk)
    assert authenticated_api_client.put(path).status_code == 400
    membership = join(channel, dmitry)
    join(channel, outsider)
    assert outsider_client.put(path).status_code == 403
    assert dmitry_client.put(path).status_code == 403

    assert authenticated_api_client.put(path).status_code == 204
    assert authenticated_api_client.put(path).status_code == 204
    membership.refresh_from_db()
    assert membership.role == Membership.Role.MODERATOR
    assert actions(channel) == [('add_moderator', 'bucky', 'dmitry')]

    response = dmitry_client.put(url(channel, 'moderators', outsider.pk))
    assert response.status_code == 403
    assert response.data['message'] == 'Only the owner of this channel can do that.'
    assert authenticated_api_client.put(url(channel, 'moderators', channel.owner_id)).status_code == 400

    assert authenticated_api_client.delete(path).status_code == 204
    membership.refresh_from_db()
    assert membership.role == Membership.Role.MEMBER
    assert actions(channel)[1:] == [('remove_moderator', 'bucky', 'dmitry')]


def test_moderators_delete_messages_of_those_with_less_say(
    authenticated_api_client, bucky, dmitry, dmitry_client, outsider, outsider_client, channel
):
    other = baker.make('users.User', username='other')
    join(channel, dmitry, Membership.Role.MODERATOR)
    join(channel, other, Membership.Role.MODERATOR)
    join(channel, outsider)
    spam = channel.messages.create(sender=outsider, content='Buy   my\ncoins ' * 40)
    by_owner = channel.messages.create(sender=bucky, content='Welcome')
    by_moderator = channel.messages.create(sender=other, content='Hello')
    by_dmitry = channel.messages.create(sender=dmitry, content='Hi')

    response = outsider_client.delete(url(channel, 'messages', by_dmitry.pk))
    assert response.status_code == 403
    assert response.data['message'] == 'Only the sender or a moderator can delete a message.'
    assert dmitry_client.delete(url(channel, 'messages', by_owner.pk)).status_code == 403
    assert dmitry_client.delete(url(channel, 'messages', by_moderator.pk)).status_code == 403

    assert dmitry_client.delete(url(channel, 'messages', spam.pk)).status_code == 204
    assert authenticated_api_client.delete(url(channel, 'messages', by_moderator.pk)).status_code == 204
    # Deleting a message of your own is not moderation, and is not written down
    assert dmitry_client.delete(url(channel, 'messages', by_dmitry.pk)).status_code == 204
    assert list(channel.messages.values_list('pk', flat=True)) == [by_owner.pk]
    assert actions(channel) == [('delete_message', 'dmitry', 'outsider'), ('delete_message', 'bucky', 'other')]
    detail = channel.moderation_actions.order_by('pk').first().detail
    assert detail.startswith('Buy my coins Buy my coins')
    assert len(detail) == 200


def test_group_owner_deletes_any_message_of_the_group(authenticated_api_client, bucky, dmitry, dmitry_client, group):
    by_owner = group.messages.create(sender=bucky, content='Mine')
    by_member = group.messages.create(sender=dmitry, content='Theirs')

    assert dmitry_client.delete(url(group, 'messages', by_owner.pk)).status_code == 403
    assert authenticated_api_client.delete(url(group, 'messages', by_member.pk)).status_code == 204
    assert not ModerationAction.objects.exists()


def test_mute_stops_writing_until_it_ends(authenticated_api_client, outsider, outsider_client, channel):
    join(channel, outsider)
    message = channel.messages.create(sender=outsider, content='Before')
    kept = channel.messages.create(sender=outsider, content='Kept')

    assert restrict(authenticated_api_client, channel, outsider, reason=' Off topic ').status_code == 204
    restriction = RoomRestriction.objects.get()
    assert (restriction.kind, restriction.reason, restriction.created_by.username) == ('mute', 'Off topic', 'bucky')
    assert timedelta(minutes=59) < restriction.expires_date - timezone.now() <= timedelta(hours=1)
    assert channel.memberships.filter(user=outsider).exists()

    for response in (
        outsider_client.post(url(channel, 'messages'), {'content': 'After'}),
        outsider_client.patch(url(channel, 'messages', message.pk), {'content': 'Changed'}),
        outsider_client.post(url(channel, 'images'), {}, format='multipart'),
    ):
        assert response.status_code == 403
        assert response.data['message'] == 'You are muted in this channel.'

    shown = outsider_client.get(url(channel)).data['restriction']
    assert shown == {
        'expires_date': restriction.expires_date.isoformat().replace('+00:00', 'Z'),
        'kind': 'mute',
        'reason': 'Off topic',
    }
    # What they wrote before is still theirs to take back
    assert outsider_client.delete(url(channel, 'messages', message.pk)).status_code == 204

    RoomRestriction.objects.update(expires_date=timezone.now() - timedelta(seconds=1))
    assert outsider_client.get(url(channel)).data['restriction'] is None
    assert outsider_client.patch(url(channel, 'messages', kept.pk), {'content': 'Changed'}).status_code == 200
    assert outsider_client.post(url(channel, 'messages'), {'content': 'After'}).status_code == 201
    # One that has ended is replaced by the next
    assert restrict(authenticated_api_client, channel, outsider, duration=86400).status_code == 204
    assert RoomRestriction.objects.count() == 1
    assert actions(channel) == [('mute', 'bucky', 'outsider'), ('mute', 'bucky', 'outsider')]
    assert list(channel.moderation_actions.order_by('pk').values_list('detail', flat=True)) == [
        '1 hour. Off topic',
        '24 hours',
    ]


@pytest.mark.parametrize(
    'data',
    (
        {'kind': 'mute'},
        {'kind': 'mute', 'duration': None},
        {'kind': 'mute', 'duration': 60},
        {'kind': 'ban', 'duration': 60},
        {'kind': 'kick', 'duration': HOUR},
        {'kind': 'ban', 'reason': 'x' * 201},
    ),
)
def test_restriction_needs_a_kind_and_a_duration_from_the_list(authenticated_api_client, outsider, channel, data):
    response = authenticated_api_client.post(url(channel, 'restrictions'), {'user_id': outsider.pk, **data})

    assert response.status_code == 400
    assert not RoomRestriction.objects.exists()


def test_ban_takes_the_user_out_and_keeps_them_out(authenticated_api_client, bucky, outsider, outsider_client, channel):
    join(channel, outsider)
    message = channel.messages.create(sender=bucky, content='Welcome')

    assert restrict(authenticated_api_client, channel, outsider, kind='ban', duration=None).status_code == 204
    assert RoomRestriction.objects.get().expires_date is None
    assert not channel.memberships.filter(user=outsider).exists()

    response = outsider_client.post(url(channel, 'join'))
    assert response.status_code == 403
    assert response.data['message'] == 'You are banned from this channel.'
    assert outsider_client.post(url(channel, 'messages'), {'content': 'Again'}).status_code == 403
    assert outsider_client.post(url(channel, 'messages', message.pk, 'report'), {'reason': 'spam'}).status_code == 403
    # A channel is public, so they can still read it, and are told why they cannot write
    detail = outsider_client.get(url(channel)).data
    assert detail['is_member'] is False
    assert detail['restriction'] == {'expires_date': None, 'kind': 'ban', 'reason': ''}
    assert outsider_client.get(url(channel, 'messages')).status_code == 200

    assert authenticated_api_client.delete(url(channel, 'restrictions', outsider.pk)).status_code == 204
    assert authenticated_api_client.delete(url(channel, 'restrictions', outsider.pk)).status_code == 404
    assert outsider_client.post(url(channel, 'join')).status_code == 200
    assert actions(channel) == [('ban', 'bucky', 'outsider'), ('unban', 'bucky', 'outsider')]


def test_nobody_restricts_those_with_as_much_say(
    authenticated_api_client, bucky, dmitry, dmitry_client, outsider, outsider_client, channel, staff_client
):
    other = baker.make('users.User', username='other')
    join(channel, dmitry, Membership.Role.MODERATOR)
    join(channel, other, Membership.Role.MODERATOR)
    join(channel, outsider)

    assert restrict(outsider_client, channel, dmitry).status_code == 403
    for target in (bucky, other, dmitry):
        response = restrict(dmitry_client, channel, target)
        assert response.status_code == 403
        assert response.data['message'] == 'You cannot moderate this member.'
    assert restrict(authenticated_api_client, channel, bucky).status_code == 403
    assert not RoomRestriction.objects.exists()

    # A moderator who is muted is a moderator no longer, and cannot be made one while it lasts
    assert restrict(authenticated_api_client, channel, other).status_code == 204
    assert channel.memberships.get(user=other).role == Membership.Role.MEMBER
    assert authenticated_api_client.put(url(channel, 'moderators', other.pk)).status_code == 400
    assert restrict(dmitry_client, channel, outsider, kind='ban').status_code == 204

    # Only the staff of the site has more say than the owner. The channel then goes to the next in line.
    assert restrict(staff_client, channel, bucky, kind='ban', duration=None).status_code == 204
    channel.refresh_from_db()
    assert channel.owner == dmitry
    assert authenticated_api_client.get(url(channel)).data['viewer_role'] is None


def test_muted_owner_moderates_nothing_while_it_lasts(authenticated_api_client, bucky, outsider, channel, staff_client):
    join(channel, outsider)
    message = channel.messages.create(sender=outsider, content='Hello')
    assert restrict(staff_client, channel, bucky).status_code == 204

    assert restrict(authenticated_api_client, channel, outsider).status_code == 403
    assert authenticated_api_client.delete(url(channel, 'messages', message.pk)).status_code == 403
    assert authenticated_api_client.get(url(channel, 'moderation')).status_code == 403
    assert authenticated_api_client.delete(url(channel)).status_code == 403


def test_staff_moderates_every_channel_but_no_group(staff_client, bucky, dmitry, channel, group):
    public = channel.messages.create(sender=bucky, content='Public')
    private = group.messages.create(sender=bucky, content='Private')

    assert staff_client.get(url(channel, 'moderation')).status_code == 200
    assert restrict(staff_client, channel, dmitry).status_code == 204
    assert staff_client.delete(url(channel, 'messages', public.pk)).status_code == 204
    assert actions(channel) == [('mute', 'staff', 'dmitry'), ('delete_message', 'staff', 'bucky')]
    # Staff that did not join the channel still writes nothing in it
    assert staff_client.post(url(channel, 'messages'), {'content': 'Hi'}).status_code == 403

    assert staff_client.get(url(group, 'moderation')).status_code == 404
    assert staff_client.delete(url(group, 'messages', private.pk)).status_code == 404
    assert restrict(staff_client, group, dmitry).status_code == 404
    assert staff_client.delete(url(group)).status_code == 404


def test_reports_reach_the_moderators_who_dismiss_or_act_on_them(
    api_client, authenticated_api_client, bucky, dmitry, dmitry_client, outsider, outsider_client, channel, group
):
    join(channel, dmitry)
    rude = channel.messages.create(sender=dmitry, content='Something rude')
    spam = channel.messages.create(sender=dmitry, content='Buy my coins')
    private = group.messages.create(sender=dmitry, content='Private')
    report = {'reason': 'harassment', 'details': ' Aimed at me '}

    assert api_client.post(url(channel, 'messages', rude.pk, 'report'), report).status_code == 401
    assert dmitry_client.post(url(channel, 'messages', rude.pk, 'report'), report).status_code == 400
    assert outsider_client.post(url(channel, 'messages', rude.pk, 'report'), {'reason': 'rude'}).status_code == 400
    assert authenticated_api_client.post(url(group, 'messages', private.pk, 'report'), report).status_code == 404
    assert not MessageReport.objects.exists()

    # Whoever reads a channel can report what is in it, member or not, and once for each message
    assert outsider_client.post(url(channel, 'messages', rude.pk, 'report'), report).status_code == 204
    assert outsider_client.post(url(channel, 'messages', rude.pk, 'report'), {'reason': 'spam'}).status_code == 204
    assert (
        authenticated_api_client.post(url(channel, 'messages', rude.pk, 'report'), {'reason': 'other'}).status_code
        == 204
    )
    assert outsider_client.post(url(channel, 'messages', spam.pk, 'report'), {'reason': 'spam'}).status_code == 204
    assert MessageReport.objects.count() == 3

    assert authenticated_api_client.get(url(channel)).data['open_report_count'] == 2
    assert outsider_client.get(url(channel)).data['open_report_count'] == 0
    assert outsider_client.get(url(channel, 'moderation')).status_code == 403
    assert api_client.get(url(channel, 'moderation')).status_code == 401

    page = authenticated_api_client.get(url(channel, 'moderation')).data
    assert [row['message']['id'] for row in page['reports']] == [spam.pk, rude.pk]
    assert page['reports'][1]['message']['content'] == 'Something rude'
    assert page['reports'][1]['message']['sender']['username'] == 'dmitry'
    assert [(row['reason'], row['details'], row['reporter']['username']) for row in page['reports'][1]['reports']] == [
        ('harassment', 'Aimed at me', 'outsider'),
        ('other', '', 'bucky'),
    ]

    assert outsider_client.delete(url(channel, 'messages', rude.pk, 'reports')).status_code == 403
    assert authenticated_api_client.delete(url(channel, 'messages', rude.pk, 'reports')).status_code == 204
    assert authenticated_api_client.delete(url(channel, 'messages', rude.pk, 'reports')).status_code == 204
    # A report that was answered is not opened again by the same reader
    assert outsider_client.post(url(channel, 'messages', rude.pk, 'report'), report).status_code == 204
    assert authenticated_api_client.delete(url(channel, 'messages', spam.pk)).status_code == 204

    page = authenticated_api_client.get(url(channel, 'moderation')).data
    assert page['reports'] == []
    assert authenticated_api_client.get(url(channel)).data['open_report_count'] == 0
    assert [
        (row['kind'], row['moderator']['username'], row['target']['username'], row['detail']) for row in page['log']
    ] == [
        ('delete_message', 'bucky', 'dmitry', 'Buy my coins'),
        ('dismiss_reports', 'bucky', 'dmitry', 'Something rude'),
    ]


def test_moderation_page_lists_who_is_restricted_now(authenticated_api_client, dmitry, outsider, channel):
    restrict(authenticated_api_client, channel, dmitry, reason='Spam')
    restrict(authenticated_api_client, channel, outsider, kind='ban', duration=None)
    RoomRestriction.objects.filter(user=dmitry).update(expires_date=timezone.now() - timedelta(seconds=1))

    page = authenticated_api_client.get(url(channel, 'moderation')).data

    assert [(row['user']['username'], row['kind'], row['created_by']['username']) for row in page['restrictions']] == [
        ('outsider', 'ban', 'bucky')
    ]
    assert page['restrictions'][0]['expires_date'] is None
    assert [row['kind'] for row in page['log']] == ['ban', 'mute']


def test_only_owner_or_staff_deletes_a_channel(
    authenticated_api_client, bucky, dmitry, dmitry_client, outsider_client, channel, group, staff_client
):
    join(channel, dmitry, Membership.Role.MODERATOR)
    channel.messages.create(sender=bucky, content='Hello')
    other = Room.objects.create(kind=Room.Kind.CHANNEL, name='spam', owner=dmitry)

    assert outsider_client.delete(url(channel)).status_code == 403
    assert dmitry_client.delete(url(channel)).status_code == 403
    assert authenticated_api_client.delete(url(group)).status_code == 404
    assert authenticated_api_client.delete(url(channel)).status_code == 204
    assert staff_client.delete(url(other)).status_code == 204
    assert list(Room.objects.values_list('pk', flat=True)) == [group.pk]


def test_moderation_is_announced_after_commit(
    authenticated_api_client, dmitry, outsider_client, channel, django_capture_on_commit_callbacks
):
    join(channel, dmitry)
    message = channel.messages.create(sender=dmitry, content='Hello')
    to_dmitry = (
        dmitry.pk,
        {'type': 'CHAT_ROOM_CHANGED', 'room_id': channel.pk, 'kind': 'channel', 'change': 'membership'},
    )

    with (
        patch.object(DirectMessageConsumer, 'stream') as private,
        patch.object(DirectMessageConsumer, 'stream_channel_change') as public,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            restrict(authenticated_api_client, channel, dmitry)
            public.assert_not_called()
        # Everyone with the channel open reads its details again. The muted user also reads their list of rooms.
        public.assert_called_once_with(channel.pk, 'moderation')
        assert [call.args for call in private.call_args_list] == [to_dmitry]

        public.reset_mock()
        with django_capture_on_commit_callbacks(execute=True):
            restrict(authenticated_api_client, channel, dmitry, kind='ban')
        assert [call.args for call in public.call_args_list] == [
            (channel.pk, 'moderation'),
            (channel.pk, 'membership', None),
        ]

        public.reset_mock()
        private.reset_mock()
        with django_capture_on_commit_callbacks(execute=True):
            outsider_client.post(url(channel, 'messages', message.pk, 'report'), {'reason': 'spam'})
            outsider_client.post(url(channel, 'messages', message.pk, 'report'), {'reason': 'spam'})
        public.assert_called_once_with(channel.pk, 'moderation')
        private.assert_not_called()

        public.reset_mock()
        with django_capture_on_commit_callbacks(execute=True):
            authenticated_api_client.delete(url(channel))
        public.assert_called_once_with(channel.pk, 'membership')


def test_owner_who_leaves_hands_the_channel_to_a_moderator_first(authenticated_api_client, dmitry, outsider, channel):
    join(channel, outsider)
    join(channel, dmitry, Membership.Role.MODERATOR)

    assert authenticated_api_client.post(url(channel, 'leave')).status_code == 204

    channel.refresh_from_db()
    assert channel.owner == dmitry
