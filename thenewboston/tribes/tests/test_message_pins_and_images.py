"""Pinning chat messages and sending pictures with them, in tribe chat and in letters between tribes."""

from datetime import timedelta
from io import BytesIO

import pytest
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from model_bakery import baker
from PIL import Image

from thenewboston.tribes.models import MessageImage, Tournament
from thenewboston.tribes.rules import MAX_MESSAGE_IMAGES, MAX_PINNED_MESSAGES
from thenewboston.tribes.services import MAX_UNSENT_MESSAGE_IMAGES, delete_unsent_message_images
from thenewboston.tribes.tasks import delete_unsent_tribes_message_images

from .test_integrity import action, client_for, snapshot
from .test_messages import activity, message_for, outsider, send  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)
MEDIA = 'http://testserver/media/'


@pytest.fixture(autouse=True)
def media_root(settings, tmp_path):
    settings.STORAGES = {
        'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
        'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
    }
    settings.MEDIA_ROOT = tmp_path
    settings.MEDIA_URL = '/media/'
    return tmp_path


def picture(size=(640, 480), name='camp.png', image_format='PNG', mode='RGB'):
    buffer = BytesIO()
    Image.new(mode, size, 'red').save(buffer, format=image_format)
    return SimpleUploadedFile(name, buffer.getvalue(), content_type=f'image/{image_format.lower()}')


def upload(client, tournament, image=None, *, expected=201):
    data = {'tournament_id': tournament.pk, 'image': image or picture()}
    response = client.post('/api/tribes/message-images', data, format='multipart')
    assert response.status_code == expected, response.data
    return response.data


def stored_files(media_root):
    return [path for path in media_root.rglob('*') if path.is_file()]


def pinned_ids(game, reader):
    return [message['id'] for message in snapshot(game[reader], game['tournament'])['pinned_messages']]


def fill_conversation(game, count):
    """Put messages straight into the tribe chat of alice, which the two seconds between sent messages would forbid."""
    tournament = Tournament.objects.get(pk=game['tournament'].pk)
    state = tournament.state
    alice = next(
        member for tribe in state['tribes'] if tribe['id'] == game['alice_tribe'] for member in tribe['members']
    )
    first = state['next_id']
    for message_id in range(first, first + count):
        state['messages'].append(
            {
                'id': message_id,
                'from_tribe_id': game['alice_tribe'],
                'to_tribe_id': game['alice_tribe'],
                'user_id': alice['id'],
                'username': alice['username'],
                'text': f'Line {message_id}',
                'created_at': timezone.now().isoformat(),
            }
        )
    state['next_id'] = first + count
    tournament.save(update_fields=['state'])
    return list(range(first, first + count))


def test_the_catalog_says_how_many_pictures_and_pins_there_can_be(tribes_game):
    catalog = snapshot(tribes_game['alice'], tribes_game['tournament'])['catalog']

    assert (catalog['message_images'], catalog['pinned_messages']) == (MAX_MESSAGE_IMAGES, MAX_PINNED_MESSAGES)


def test_a_new_message_is_not_pinned_and_has_no_pictures(tribes_game):
    message = send(tribes_game, 'alice', 'bob', 'Shall we be allies?')

    assert (message['pinned'], message['images']) == (None, [])
    assert snapshot(tribes_game['alice'], tribes_game['tournament'])['pinned_messages'] == []


def test_a_pinned_letter_is_pinned_for_both_tribes_and_says_who_pinned_it(tribes_game):
    game = tribes_game
    message = send(game, 'alice', 'bob', 'We will never attack you.')

    state = action(game['bob'], game['tournament'], 'pin_message', message_id=message['id'])

    pin = state['messages'][-1]['pinned']
    bob = snapshot(game['bob'], game['tournament'])['viewer']
    assert (pin['user_id'], pin['username']) == (bob['id'], bob['username'])
    assert pin['at'] is not None
    for reader in ('alice', 'bob'):
        assert message_for(game, reader, message['id'])['pinned'] == pin
        pinned = snapshot(game[reader], game['tournament'])['pinned_messages']
        assert [(entry['id'], entry['text'], entry['pinned']) for entry in pinned] == [
            (message['id'], 'We will never attack you.', pin)
        ]
    assert activity(game, 'bob') == ['Pinned a message in the letters with United States.']
    assert activity(game, 'alice') == ['Sent a message to India.']


def test_a_pin_in_tribe_chat_stays_with_the_tribe(tribes_game):
    game = tribes_game
    message = send(game, 'alice', 'alice', 'Gather timber first.')

    action(game['alice'], game['tournament'], 'pin_message', message_id=message['id'])

    assert pinned_ids(game, 'alice') == [message['id']]
    assert pinned_ids(game, 'bob') == []
    assert activity(game, 'alice')[-1] == 'Pinned a message in the country chat.'


def test_anyone_in_the_conversation_can_take_a_pin_off(tribes_game):
    game = tribes_game
    message = send(game, 'alice', 'bob', 'The border stays open.')
    action(game['alice'], game['tournament'], 'pin_message', message_id=message['id'])

    state = action(game['bob'], game['tournament'], 'unpin_message', message_id=message['id'])

    assert state['messages'][-1]['pinned'] is None
    assert pinned_ids(game, 'alice') == pinned_ids(game, 'bob') == []
    assert activity(game, 'bob') == ['Unpinned a message in the letters with United States.']


def test_pinning_or_unpinning_twice_changes_nothing(tribes_game):
    game = tribes_game
    message = send(game, 'alice', 'alice', 'Meet at the furnace.')

    action(game['alice'], game['tournament'], 'unpin_message', message_id=message['id'])
    first = action(game['alice'], game['tournament'], 'pin_message', message_id=message['id'])
    second = action(game['alice'], game['tournament'], 'pin_message', message_id=message['id'])

    assert second['messages'][-1]['pinned'] == first['messages'][-1]['pinned']
    assert activity(game, 'alice') == ['Sent a message to United States.', 'Pinned a message in the country chat.']


def test_a_tribe_outside_a_conversation_cannot_pin_in_it(tribes_game, outsider):  # noqa: F811
    game = tribes_game
    letter = send(game, 'alice', 'bob', 'Between the two of us.')
    chat = send(game, 'alice', 'alice', 'Only for us.')
    action(game['alice'], game['tournament'], 'pin_message', message_id=letter['id'])

    for message, name in [(letter, 'pin_message'), (letter, 'unpin_message'), (chat, 'pin_message')]:
        action(outsider, game['tournament'], name, message_id=message['id'], expected=404)
    action(game['bob'], game['tournament'], 'pin_message', message_id=chat['id'], expected=404)

    assert pinned_ids(game, 'alice') == [letter['id']]
    assert snapshot(outsider, game['tournament'])['pinned_messages'] == []


def test_a_deleted_message_is_no_longer_pinned_and_cannot_be_pinned(tribes_game):
    game = tribes_game
    message = send(game, 'alice', 'bob', 'A promise.')
    action(game['bob'], game['tournament'], 'pin_message', message_id=message['id'])

    state = action(game['alice'], game['tournament'], 'delete_message', message_id=message['id'])

    assert state['messages'][-1]['pinned'] is None
    assert pinned_ids(game, 'bob') == []
    action(game['bob'], game['tournament'], 'pin_message', message_id=message['id'], expected=400)


def test_a_conversation_keeps_a_limited_number_of_pins(tribes_game):
    game = tribes_game
    ids = fill_conversation(game, MAX_PINNED_MESSAGES + 1)
    letter = send(game, 'alice', 'bob', 'Another conversation has its own pins.')
    for message_id in ids[:MAX_PINNED_MESSAGES]:
        action(game['alice'], game['tournament'], 'pin_message', message_id=message_id)

    response = action(game['alice'], game['tournament'], 'pin_message', message_id=ids[-1], expected=400)

    assert 'Unpin one first' in str(response)
    action(game['alice'], game['tournament'], 'pin_message', message_id=letter['id'])
    action(game['alice'], game['tournament'], 'unpin_message', message_id=ids[0])
    action(game['alice'], game['tournament'], 'pin_message', message_id=ids[-1])
    assert pinned_ids(game, 'alice') == [*ids[1:], letter['id']]


def test_a_pinned_message_stays_at_hand_after_it_left_the_latest_messages(tribes_game):
    game = tribes_game
    old = send(game, 'alice', 'alice', 'Rules of this country.')
    action(game['alice'], game['tournament'], 'pin_message', message_id=old['id'])
    fill_conversation(game, 200)

    state = snapshot(game['alice'], game['tournament'])

    assert old['id'] not in [message['id'] for message in state['messages']]
    assert [message['id'] for message in state['pinned_messages']] == [old['id']]
    page = game['alice'].get('/api/tribes/messages', {'tournament_id': game['tournament'].pk, 'before': old['id'] + 1})
    assert page.data['results'][0]['pinned']['username'] == state['viewer']['username']


def test_pins_are_locked_once_the_tournament_has_ended(active_game):
    game = active_game
    message = send(game, 'alice', 'alice', 'Well played.')
    tournament = game['tournament']
    tournament.refresh_from_db()
    tournament.ends_at = timezone.now() - timedelta(seconds=1)
    tournament.save(update_fields=['ends_at'])

    action(game['alice'], tournament, 'pin_message', message_id=message['id'], expected=400)

    assert pinned_ids(game, 'alice') == []


def test_an_uploaded_picture_is_stored_as_a_bounded_jpeg_with_its_size(tribes_game, media_root):
    game = tribes_game

    small = upload(game['alice'], game['tournament'])
    large = upload(game['alice'], game['tournament'], picture(size=(4000, 1000), mode='RGBA'))

    assert (small['width'], small['height']) == (640, 480)
    assert (large['width'], large['height']) == (1600, 400)
    for image in (small, large):
        assert image['image'].startswith(f'{MEDIA}images/tribes/messages/') and image['image'].endswith('.jpg')
        with Image.open(default_storage.open(image['image'].removeprefix(MEDIA))) as stored:
            assert (stored.format, stored.size) == ('JPEG', (image['width'], image['height']))
    assert list(MessageImage.objects.values_list('message_id', flat=True)) == [None, None]


def test_a_message_can_be_pictures_alone_and_shows_them_in_the_order_given(tribes_game):
    game = tribes_game
    first = upload(game['alice'], game['tournament'])
    second = upload(game['alice'], game['tournament'], picture(size=(300, 900)))

    state = action(
        game['alice'],
        game['tournament'],
        'message',
        to_tribe_id=game['bob_tribe'],
        image_ids=[second['id'], first['id']],
    )

    message = state['messages'][-1]
    assert message['text'] == ''
    assert message['images'] == [second, first]
    assert message_for(game, 'bob', message['id'])['images'] == [second, first]
    assert set(MessageImage.objects.values_list('message_id', flat=True)) == {message['id']}
    page = game['bob'].get('/api/tribes/messages', {'tournament_id': game['tournament'].pk})
    assert page.data['results'][0]['images'] == [second, first]


def test_a_message_with_words_and_pictures_keeps_both(tribes_game):
    game = tribes_game
    image = upload(game['alice'], game['tournament'])

    state = action(game['alice'], game['tournament'], 'message', text=' Our new wall ', image_ids=[image['id']])

    assert (state['messages'][-1]['text'], state['messages'][-1]['images']) == ('Our new wall', [image])


@pytest.mark.parametrize('fields', [{}, {'text': '  '}, {'text': '', 'image_ids': []}])
def test_a_message_needs_words_or_pictures(tribes_game, fields):
    action(tribes_game['alice'], tribes_game['tournament'], 'message', expected=400, **fields)

    assert snapshot(tribes_game['alice'], tribes_game['tournament'])['messages'] == []


@pytest.mark.parametrize('image_ids', ['1', 1, [1.5], ['1'], [True], [0], [None], {'id': 1}])
def test_malformed_picture_lists_are_refused(tribes_game, image_ids):
    game = tribes_game
    upload(game['alice'], game['tournament'])

    action(game['alice'], game['tournament'], 'message', text='Look', image_ids=image_ids, expected=400)

    assert snapshot(game['alice'], game['tournament'])['messages'] == []


def test_a_picture_is_sent_once_and_only_by_whoever_uploaded_it(tribes_game):
    game = tribes_game
    tournament = game['tournament']
    own = upload(game['alice'], tournament)
    foreign = upload(game['bob'], tournament)

    action(game['alice'], tournament, 'message', image_ids=[own['id'], own['id']], expected=400)
    action(game['alice'], tournament, 'message', image_ids=[foreign['id']], expected=400)
    action(game['alice'], tournament, 'message', image_ids=[own['id'], 999_999], expected=400)
    assert list(MessageImage.objects.values_list('message_id', flat=True)) == [None, None]
    sent = action(game['alice'], tournament, 'message', image_ids=[own['id']])['messages'][-1]
    tournament.refresh_from_db()
    tournament.state['messages'][-1]['created_at'] = (timezone.now() - timedelta(seconds=5)).isoformat()
    tournament.save(update_fields=['state'])

    response = action(game['alice'], tournament, 'message', image_ids=[own['id']], expected=400)

    assert 'no longer available' in str(response)
    assert [message['id'] for message in snapshot(game['alice'], tournament)['messages']] == [sent['id']]


def test_a_message_shows_a_limited_number_of_pictures(tribes_game):
    game = tribes_game
    ids = [upload(game['alice'], game['tournament'])['id'] for _ in range(MAX_MESSAGE_IMAGES + 1)]

    action(game['alice'], game['tournament'], 'message', image_ids=ids, expected=400)
    state = action(game['alice'], game['tournament'], 'message', image_ids=ids[:MAX_MESSAGE_IMAGES])

    assert [image['id'] for image in state['messages'][-1]['images']] == ids[:MAX_MESSAGE_IMAGES]


def test_a_retried_message_does_not_send_its_pictures_twice(tribes_game):
    game = tribes_game
    image = upload(game['alice'], game['tournament'])
    request_id = '6f0c4c0e-7a57-4c58-9d5f-1f4a3a5f3b11'

    for _ in range(2):
        state = action(game['alice'], game['tournament'], 'message', request_id=request_id, image_ids=[image['id']])

    assert [message['images'] for message in state['messages']] == [[image]]


def test_only_members_of_a_running_tournament_upload_pictures(tribes_game, media_root):
    game = tribes_game
    tournament = game['tournament']
    spectator = client_for(baker.make('users.User', username='erin'))

    upload(client_for(), tournament, expected=401)
    upload(spectator, tournament, expected=403)
    response = game['alice'].post(
        '/api/tribes/message-images', {'tournament_id': tournament.pk + 99, 'image': picture()}, format='multipart'
    )
    assert response.status_code == 404
    Tournament.objects.filter(pk=tournament.pk).update(
        status='finished', starts_at=timezone.now() - timedelta(days=8), ends_at=timezone.now() - timedelta(days=1)
    )
    upload(game['alice'], tournament, expected=400)

    assert not MessageImage.objects.exists()
    assert stored_files(media_root) == []


def test_only_pictures_of_a_supported_kind_are_stored(tribes_game, media_root):
    game = tribes_game
    notes = SimpleUploadedFile('notes.png', b'These are not pixels.', content_type='image/png')

    upload(game['alice'], game['tournament'], notes, expected=400)
    response = upload(game['alice'], game['tournament'], picture(name='camp.gif', image_format='GIF'), expected=400)

    assert [str(error['message']) for error in response['image']] == ['Choose a JPEG, PNG, or WebP image.']
    assert stored_files(media_root) == []


def test_unsent_pictures_are_limited_per_player(tribes_game):
    game = tribes_game
    owner = snapshot(game['alice'], game['tournament'])['viewer']['id']
    baker.make(
        MessageImage,
        tournament=game['tournament'],
        owner_id=owner,
        image='images/tribes/messages/waiting.jpg',
        _quantity=MAX_UNSENT_MESSAGE_IMAGES,
    )

    response = upload(game['alice'], game['tournament'], expected=400)

    assert 'too many pictures' in str(response)
    upload(game['bob'], game['tournament'])


def test_deleting_a_message_removes_its_pictures_for_good(tribes_game, media_root):
    game = tribes_game
    image = upload(game['alice'], game['tournament'])
    kept = upload(game['alice'], game['tournament'])
    message = action(game['alice'], game['tournament'], 'message', text='Our map', image_ids=[image['id']])['messages'][
        -1
    ]
    assert len(stored_files(media_root)) == 2

    state = action(game['alice'], game['tournament'], 'delete_message', message_id=message['id'])

    assert (state['messages'][-1]['text'], state['messages'][-1]['images']) == ('', [])
    assert message_for(game, 'alice', message['id'])['images'] == []
    assert list(MessageImage.objects.values_list('pk', flat=True)) == [kept['id']]
    assert [path.name for path in stored_files(media_root)] == [kept['image'].rsplit('/', 1)[-1]]
    assert 'images/tribes/messages' not in str(Tournament.objects.get(pk=game['tournament'].pk).state['messages'])


def test_the_words_of_a_message_with_pictures_can_be_removed_but_not_its_pictures(tribes_game):
    game = tribes_game
    image = upload(game['alice'], game['tournament'])
    message = action(game['alice'], game['tournament'], 'message', text='Our map', image_ids=[image['id']])['messages'][
        -1
    ]

    state = action(game['alice'], game['tournament'], 'edit_message', message_id=message['id'], text='')

    edited = state['messages'][-1]
    assert (edited['text'], edited['images']) == ('', [image])
    assert edited['edited_at'] is not None


def test_unsent_pictures_are_removed_after_a_day_with_their_files(tribes_game, media_root):
    game = tribes_game
    old = upload(game['alice'], game['tournament'])
    recent = upload(game['alice'], game['tournament'])
    sent = upload(game['alice'], game['tournament'])
    action(game['alice'], game['tournament'], 'message', image_ids=[sent['id']])
    long_ago = timezone.now() - timedelta(hours=25)
    MessageImage.objects.filter(pk__in=[old['id'], sent['id']]).update(created_at=long_ago)

    assert delete_unsent_tribes_message_images() == 1
    assert delete_unsent_message_images() == 0

    assert set(MessageImage.objects.values_list('pk', flat=True)) == {recent['id'], sent['id']}
    names = {path.name for path in stored_files(media_root)}
    assert names == {image['image'].rsplit('/', 1)[-1] for image in (recent, sent)}
