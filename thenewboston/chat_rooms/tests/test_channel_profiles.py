from io import BytesIO
from unittest.mock import patch

import pytest
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from thenewboston.chat_rooms.models import Membership, Room, RoomRestriction
from thenewboston.direct_messages.consumers import DirectMessageConsumer

pytestmark = pytest.mark.django_db
URL = '/api/rooms'


@pytest.fixture(autouse=True)
def media_root(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


def avatar(image_format='PNG'):
    buffer = BytesIO()
    exif = Image.Exif()
    exif[0x010F] = 'Camera maker'
    Image.new('RGB', (400, 200), 'red').save(buffer, format=image_format, exif=exif)
    return SimpleUploadedFile(
        f'photo.{image_format.lower()}', buffer.getvalue(), content_type=f'image/{image_format.lower()}'
    )


def test_create_channel_shares_one_thumbnail_and_description_with_members_and_visitors(
    api_client, authenticated_api_client, outsider_client
):
    created = authenticated_api_client.post(
        URL,
        {'kind': 'channel', 'name': 'trees', 'description': '  Share your bonsai!  ', 'avatar': avatar('JPEG')},
        format='multipart',
    )
    assert created.status_code == 201
    room = Room.objects.get(pk=created.data['id'])
    assert room.avatar.name.startswith('chat/avatars/') and room.avatar.name.endswith('.jpg')
    with Image.open(room.avatar) as stored:
        assert stored.size == (128, 128)
        assert stored.format == 'JPEG'
        assert not stored.getexif()

    for data in (
        created.data,
        api_client.get(f'{URL}/{room.pk}').data,
        api_client.get(f'{URL}/channels').data['results'][0],
        authenticated_api_client.get(URL).data['results'][0],
        outsider_client.post(f'{URL}/{room.pk}/join').data,
    ):
        assert data['avatar'] == room.avatar.url
        assert data['description'] == 'Share your bonsai!'


def test_owner_edits_fields_independently_and_clears_them(
    authenticated_api_client, channel, django_capture_on_commit_callbacks
):
    path = f'{URL}/{channel.pk}'
    original = authenticated_api_client.get(path).data
    assert original['avatar'] is None and original['description'] == ''

    with (
        patch.object(DirectMessageConsumer, 'stream_channel_change') as stream,
        django_capture_on_commit_callbacks(execute=True),
    ):
        updated = authenticated_api_client.patch(path, {'description': '  First line\nSecond line  '})
        stream.assert_not_called()
    stream.assert_called_once_with(channel.pk, 'membership', None)
    assert updated.status_code == 200
    assert updated.data == original | {'description': 'First line\nSecond line'}

    uploaded = authenticated_api_client.patch(path, {'avatar': avatar()}, format='multipart')
    channel.refresh_from_db()
    first = channel.avatar.name
    assert uploaded.data == updated.data | {'avatar': channel.avatar.url}

    with django_capture_on_commit_callbacks(execute=True):
        replaced = authenticated_api_client.patch(
            path, {'avatar': avatar('WEBP'), 'description': ''}, format='multipart'
        )
        assert default_storage.exists(first)
    channel.refresh_from_db()
    second = channel.avatar.name
    assert replaced.data == original | {'avatar': channel.avatar.url}
    assert first != second and not default_storage.exists(first)
    assert default_storage.exists(second)

    with django_capture_on_commit_callbacks(execute=True):
        assert authenticated_api_client.patch(path, {'avatar': None}).data == original
    assert not default_storage.exists(second)


def test_channel_deletion_cleans_up_its_avatar(authenticated_api_client, channel, django_capture_on_commit_callbacks):
    path = f'{URL}/{channel.pk}'
    authenticated_api_client.patch(path, {'avatar': avatar()}, format='multipart')
    channel.refresh_from_db()
    with django_capture_on_commit_callbacks(execute=True):
        assert authenticated_api_client.delete(path).status_code == 204
        assert default_storage.exists(channel.avatar.name)
    assert not default_storage.exists(channel.avatar.name)


def test_only_current_unrestricted_owner_can_edit(
    api_client, authenticated_api_client, bucky, channel, dmitry, dmitry_client, outsider, outsider_client
):
    path = f'{URL}/{channel.pk}'
    data = {'description': 'New goal'}
    assert api_client.patch(path, data).status_code == 401
    assert outsider_client.patch(path, data).status_code == 403
    channel.memberships.create(user=outsider)
    assert outsider_client.patch(path, data).status_code == 403
    outsider.is_staff = True
    outsider.save(update_fields=['is_staff'])
    assert outsider_client.patch(path, data).status_code == 403
    channel.memberships.create(user=dmitry, role=Membership.Role.MODERATOR)
    assert dmitry_client.patch(path, {'avatar': avatar()}, format='multipart').status_code == 403
    mute = channel.restrictions.create(user=bucky, created_by=outsider, kind=RoomRestriction.Kind.MUTE)
    assert authenticated_api_client.patch(path, data).status_code == 403
    mute.delete()
    channel.refresh_from_db()
    assert not channel.avatar and not channel.description

    assert authenticated_api_client.post(f'{path}/leave').status_code == 204
    assert authenticated_api_client.post(f'{path}/join').status_code == 200
    assert authenticated_api_client.patch(path, data).status_code == 403
    assert dmitry_client.patch(path, data).status_code == 200


def test_private_groups_do_not_support_channel_profiles(authenticated_api_client, dmitry, group, outsider_client):
    create = {'kind': 'group', 'name': 'Group', 'member_ids': [dmitry.pk]}
    path = f'{URL}/{group.pk}'
    for data in ({'description': 'Group description'}, {'avatar': avatar()}):
        assert authenticated_api_client.post(URL, create | data, format='multipart').status_code == 400
    assert authenticated_api_client.patch(path, {'description': 'No'}).status_code == 404
    assert outsider_client.patch(path, {'description': 'No'}).status_code == 404


def test_description_limit_and_patch_allowlist(authenticated_api_client, channel):
    path = f'{URL}/{channel.pk}'
    data = {'kind': 'channel', 'name': 'trees'}
    assert authenticated_api_client.post(URL, data | {'description': 'x' * 501}).status_code == 400
    assert authenticated_api_client.post(URL, data | {'description': 'x' * 500}).status_code == 201
    for invalid in (
        {},
        {'description': 'x' * 501},
        {'description': None},
        {'avatar': 'https://example.test/image.png'},
        {'description': 'No', 'owner': 1},
        {'name': 'renamed'},
        {'kind': 'group'},
    ):
        assert authenticated_api_client.patch(path, invalid).status_code == 400
    channel.refresh_from_db()
    assert channel.description == '' and not channel.avatar


def test_invalid_uploads_and_duplicate_names_leave_no_files(authenticated_api_client, channel, tmp_path):
    path = f'{URL}/{channel.pk}'
    for file in (SimpleUploadedFile('notes.png', b'not an image', content_type='image/png'), avatar('GIF')):
        response = authenticated_api_client.patch(path, {'avatar': file, 'description': 'No'}, format='multipart')
        assert response.status_code == 400 and 'avatar' in response.data
    for limit in ('MAX_BYTES', 'MAX_PIXELS'):
        with patch(f'thenewboston.chat_rooms.images.{limit}', 1):
            response = authenticated_api_client.patch(path, {'avatar': avatar()}, format='multipart')
            assert response.status_code == 400 and 'avatar' in response.data
    duplicate = {'kind': 'channel', 'name': channel.name, 'avatar': avatar()}
    assert authenticated_api_client.post(URL, duplicate, format='multipart').status_code == 400
    channel.refresh_from_db()
    assert not channel.avatar and not channel.description
    assert not list(tmp_path.rglob('*.jpg'))
