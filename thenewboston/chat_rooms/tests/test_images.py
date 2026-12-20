from datetime import timedelta
from io import BytesIO

import pytest
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from PIL import Image

from thenewboston.chat_rooms.models import Membership, RoomMessage, RoomMessageImage
from thenewboston.chat_rooms.tasks import delete_unsent_room_images_task
from thenewboston.chat_rooms.views import MAX_UNSENT_IMAGES

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def media_root(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


def make_file(size=(8, 4), image_format='PNG', mode='RGB', **options):
    buffer = BytesIO()
    Image.new(mode, size, 'red').save(buffer, format=image_format, **options)
    name = f'photo.{image_format.lower()}'
    return SimpleUploadedFile(name, buffer.getvalue(), content_type=f'image/{image_format.lower()}')


def make_image(room, uploader, message=None, **fields):
    return RoomMessageImage.objects.create(
        room=room, uploader=uploader, message=message, image=make_file(), width=8, height=4, **fields
    )


def upload(client, room, file=None):
    return client.post(f'/api/rooms/{room.pk}/images', {'image': file or make_file()}, format='multipart')


def messages(room):
    return f'/api/rooms/{room.pk}/messages'


def test_upload_stores_a_bounded_picture_without_what_the_camera_wrote(authenticated_api_client, bucky, channel):
    exif = Image.Exif()
    exif[0x0112] = 6  # Taken with the camera on its side
    exif[0x010F] = 'Camera maker'

    response = upload(authenticated_api_client, channel, make_file((3200, 1600), 'JPEG', exif=exif))

    assert response.status_code == 201
    image = RoomMessageImage.objects.get()
    assert response.data == {'id': image.pk, 'image': image.image.url, 'width': 800, 'height': 1600}
    assert (image.room, image.uploader, image.message) == (channel, bucky, None)
    assert image.image.name.startswith('chat/') and image.image.name.endswith('.jpg')
    with Image.open(default_storage.open(image.image.name)) as stored:
        assert stored.format == 'JPEG'
        assert stored.size == (800, 1600)
        assert not stored.getexif()


def test_see_through_picture_is_stored_on_white(authenticated_api_client, group):
    response = upload(authenticated_api_client, group, make_file(mode='RGBA', size=(2, 2)))

    assert response.status_code == 201
    image = RoomMessageImage.objects.get()
    with Image.open(default_storage.open(image.image.name)) as stored:
        assert stored.mode == 'RGB'


@pytest.mark.parametrize(
    'file',
    (
        SimpleUploadedFile('notes.png', b'not an image', content_type='image/png'),
        make_file(image_format='GIF'),
        None,
    ),
)
def test_upload_takes_only_a_jpeg_png_or_webp_picture(authenticated_api_client, channel, file):
    data = {'image': file} if file else {}
    response = authenticated_api_client.post(f'/api/rooms/{channel.pk}/images', data, format='multipart')

    assert response.status_code == 400
    assert 'image' in response.data
    assert not RoomMessageImage.objects.exists()


def test_only_members_upload(api_client, outsider_client, channel, group):
    assert upload(api_client, channel).status_code == 401
    assert upload(outsider_client, channel).status_code == 403
    assert upload(outsider_client, group).status_code == 404
    assert not RoomMessageImage.objects.exists()


def test_unsent_pictures_of_a_user_are_limited(authenticated_api_client, bucky, channel):
    for _ in range(MAX_UNSENT_IMAGES - 1):
        make_image(channel, bucky)
    make_image(channel, bucky, message=channel.messages.create(sender=bucky, content='Sent'))

    assert upload(authenticated_api_client, channel).status_code == 201
    response = upload(authenticated_api_client, channel)
    assert response.status_code == 400
    assert response.data['image'][0]['message'] == 'You have too many images that were not sent. Try again later.'


def test_message_carries_its_pictures_in_the_given_order(authenticated_api_client, bucky, dmitry_client, group):
    first, second, third = (make_image(group, bucky) for _ in range(3))

    sent = authenticated_api_client.post(messages(group), {'content': 'Look', 'image_ids': [third.pk, first.pk]})

    assert sent.status_code == 201
    assert [image['id'] for image in sent.data['images']] == [third.pk, first.pk]
    assert sent.data['images'][0] == {'id': third.pk, 'image': third.image.url, 'width': 8, 'height': 4}
    assert dmitry_client.get(messages(group)).data['results'] == [sent.data]
    second.refresh_from_db()
    assert second.message is None

    # Pictures alone make a message. Text alone still does, and nothing at all does not.
    alone = authenticated_api_client.post(messages(group), {'image_ids': [second.pk]})
    assert alone.status_code == 201
    assert alone.data['content'] == ''
    assert authenticated_api_client.post(messages(group), {'content': 'Words'}).data['images'] == []
    for data in ({}, {'content': '   '}, {'content': '', 'image_ids': []}):
        response = authenticated_api_client.post(messages(group), data)
        assert response.status_code == 400
        assert response.data == {'content': [{'message': 'This field may not be blank.', 'code': 'blank'}]}


def test_message_takes_only_unsent_pictures_of_its_sender_and_room(
    authenticated_api_client, bucky, dmitry, channel, group
):
    mine = make_image(group, bucky)
    sent = make_image(group, bucky, message=group.messages.create(sender=bucky, content='Sent'))
    theirs = make_image(group, dmitry)
    elsewhere = make_image(channel, bucky)
    count = RoomMessage.objects.count()

    for image_ids in ([sent.pk], [theirs.pk], [elsewhere.pk], [mine.pk, mine.pk], [mine.pk, 10**6], ['x']):
        response = authenticated_api_client.post(messages(group), {'content': 'Look', 'image_ids': image_ids})
        assert response.status_code == 400
        assert 'image_ids' in response.data
    too_many = [make_image(group, bucky).pk for _ in range(11)]
    assert authenticated_api_client.post(messages(group), {'image_ids': too_many}).status_code == 400

    assert RoomMessage.objects.count() == count
    mine.refresh_from_db()
    assert mine.message is None


def test_text_can_be_taken_off_a_message_only_when_it_has_pictures(authenticated_api_client, bucky, group):
    image = make_image(group, bucky)
    with_picture = authenticated_api_client.post(messages(group), {'content': 'Look', 'image_ids': [image.pk]}).data
    words = authenticated_api_client.post(messages(group), {'content': 'Words'}).data

    edited = authenticated_api_client.patch(f'{messages(group)}/{with_picture["id"]}', {'content': ''})
    assert edited.status_code == 200
    assert edited.data['content'] == ''
    assert [row['id'] for row in edited.data['images']] == [image.pk]
    assert authenticated_api_client.patch(f'{messages(group)}/{words["id"]}', {'content': ' '}).status_code == 400


def test_files_go_with_their_message(
    authenticated_api_client, bucky, dmitry, channel, django_capture_on_commit_callbacks
):
    Membership.objects.create(room=channel, user=dmitry)
    message = channel.messages.create(sender=dmitry, content='Look')
    image = make_image(channel, dmitry, message=message)
    name = image.image.name
    assert default_storage.exists(name)

    with django_capture_on_commit_callbacks(execute=True):
        response = authenticated_api_client.delete(f'{messages(channel)}/{message.pk}')

    assert response.status_code == 204
    assert not RoomMessageImage.objects.exists()
    assert not default_storage.exists(name)
    # What the moderators keep of a deleted message says that it had a picture
    assert channel.moderation_actions.get().detail == 'Look [1 image]'


def test_pictures_that_were_never_sent_are_deleted_after_a_day(bucky, channel, django_capture_on_commit_callbacks):
    message = channel.messages.create(sender=bucky, content='Sent')
    old = make_image(channel, bucky)
    old_sent = make_image(channel, bucky, message=message)
    new = make_image(channel, bucky)
    RoomMessageImage.objects.filter(pk__in=[old.pk, old_sent.pk]).update(
        created_date=timezone.now() - timedelta(hours=25)
    )

    with django_capture_on_commit_callbacks(execute=True):
        assert delete_unsent_room_images_task() == 1

    assert set(RoomMessageImage.objects.values_list('pk', flat=True)) == {old_sent.pk, new.pk}
    assert not default_storage.exists(old.image.name)
    assert default_storage.exists(old_sent.image.name)


def test_saved_message_shows_its_pictures(authenticated_api_client, bucky, channel):
    message = channel.messages.create(sender=bucky, content='Look')
    image = make_image(channel, bucky, message=message)

    assert authenticated_api_client.put(f'/api/saved-items/room_message/{message.pk}').status_code == 204

    saved = authenticated_api_client.get('/api/saved-items').data['results'][0]
    assert saved['images'] == [{'id': image.pk, 'image': image.image.url, 'width': 8, 'height': 4}]
