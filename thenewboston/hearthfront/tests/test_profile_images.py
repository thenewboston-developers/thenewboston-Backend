"""Only normalized bounded raster images become public profile assets."""

import struct
import zlib
from io import BytesIO

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from PIL import Image, PngImagePlugin

from thenewboston.hearthfront import profiles, services
from thenewboston.hearthfront.models import PlayerImage
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db


@pytest.fixture
def player():
    return create_player('image-owner', 'Fort!Media!Photos!8163')


@pytest.fixture
def client(player):
    client = Client()
    client.force_login(player.user)
    return client


def upload(format='PNG', size=(64, 32), **options):
    output = BytesIO()
    Image.new('RGB', size, '#386b4c').save(output, format=format, **options)
    return SimpleUploadedFile('profile.' + format.lower(), output.getvalue(), content_type='image/' + format.lower())


def huge_png(width, height):
    def chunk(kind, value):
        return struct.pack('>I', len(value)) + kind + value + struct.pack('>I', zlib.crc32(kind + value))

    content = b'\x89PNG\r\n\x1a\n'
    content += chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
    content += chunk(b'IDAT', zlib.compress(b'\x00\x00\x00\x00'))
    content += chunk(b'IEND', b'')
    return SimpleUploadedFile('huge.png', content, content_type='image/png')


def test_avatar_normalizes_metadata_and_persists_versioned_safe_public_bytes(client, player):
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text('Comment', 'PRIVATE-METADATA')
    response = client.post('/api/hearthfront/me/avatar', {'file': upload(pnginfo=metadata)})
    assert response.status_code == 200, response.content
    me = response.json()
    assert me['user']['username'] == player.user.username
    assert me['fort_image_url'] is None
    url = me['avatar_url']
    stored = PlayerImage.objects.get(player=player, kind='avatar')
    assert (stored.width, stored.height) == (512, 512)
    assert str(stored.version) in url
    assert len(stored.content) <= 512 * 1024
    public = Client().get(url)
    assert public.status_code == 200
    assert public.content == bytes(stored.content)
    assert public['Content-Type'] == 'image/webp'
    assert public['X-Content-Type-Options'] == 'nosniff'
    assert 'immutable' in public['Cache-Control']
    assert b'PRIVATE-METADATA' not in public.content
    with Image.open(BytesIO(public.content)) as image:
        assert image.format == 'WEBP' and image.size == (512, 512)
        assert not image.getexif() and 'icc_profile' not in image.info
    assert Client().get(url, HTTP_IF_NONE_MATCH=public['ETag']).status_code == 304
    head = Client().head(url)
    assert head.status_code == 200 and head.content == b''
    assert int(head['Content-Length']) == len(public.content)
    assert client.get('/api/hearthfront/me').json()['avatar_url'] == url
    assert Client().get(f'/api/hearthfront/profiles/{player.user.username}').json()['avatar_url'] == url
    assert Client().get('/api/hearthfront/players').json()['results'][0]['avatar_url'] == url


def test_fort_image_preserves_aspect_ratio_and_tracks_replace_delete_urls(client, player):
    first = client.post('/api/hearthfront/me/fort-image', {'file': upload('JPEG', (2000, 1000))})
    assert first.status_code == 200
    first_url = first.json()['fort_image_url']
    stored = PlayerImage.objects.get(player=player, kind='fort')
    assert (stored.width, stored.height) == (1600, 800)
    match = services.start_match(player)
    assert match['fort_image_url'] == first_url.removeprefix('http://testserver')
    second = client.post('/api/hearthfront/me/fort-image', {'file': upload('WEBP', (800, 400))})
    assert second.status_code == 200
    second_url = second.json()['fort_image_url']
    assert first_url != second_url
    assert PlayerImage.objects.filter(player=player, kind='fort').count() == 1
    assert Client().get(first_url).status_code == 404
    assert Client().get(second_url).status_code == 200
    assert services.get_match(player, match['id'])['fort_image_url'] == second_url.removeprefix('http://testserver')
    removed = client.delete('/api/hearthfront/me/fort-image')
    assert removed.status_code == 200 and removed.json()['fort_image_url'] is None
    assert Client().get(second_url).status_code == 404
    assert services.get_match(player, match['id'])['fort_image_url'] is None
    assert client.delete('/api/hearthfront/me/fort-image').status_code == 200


def test_orientation_is_applied_before_image_metadata_is_stripped(client):
    exif = Image.Exif()
    exif[274] = 6
    exif[315] = 'PRIVATE-ARTIST'
    response = client.post('/api/hearthfront/me/fort-image', {'file': upload('JPEG', (80, 40), exif=exif)})
    assert response.status_code == 200
    with Image.open(BytesIO(Client().get(response.json()['fort_image_url']).content)) as image:
        assert image.size == (40, 80)
        assert not image.getexif()


def test_upload_and_delete_require_authentication_and_csrf(player):
    anonymous = Client()
    assert anonymous.post('/api/hearthfront/me/avatar', {'file': upload()}).status_code == 401
    assert anonymous.delete('/api/hearthfront/me/avatar').status_code == 401
    client = Client(enforce_csrf_checks=True)
    client.force_login(player.user)
    denied = client.post('/api/hearthfront/me/avatar', {'file': upload()})
    assert denied.status_code == 403 and denied.json()['code'] == 'permission_denied'
    csrf = client.get('/api/hearthfront/csrf').json()['csrfToken']
    accepted = client.post('/api/hearthfront/me/avatar', {'file': upload()}, HTTP_X_CSRFTOKEN=csrf)
    assert accepted.status_code == 200
    denied = client.delete('/api/hearthfront/me/avatar')
    assert denied.status_code == 403 and denied.json()['code'] == 'permission_denied'
    assert client.delete('/api/hearthfront/me/avatar', HTTP_X_CSRFTOKEN=csrf).status_code == 200


def test_images_only_update_the_authenticated_owner(client, player):
    other = create_player('other-image-owner', 'Storm!Portrait!9031')
    own = client.post('/api/hearthfront/me/avatar', {'file': upload()}).json()['avatar_url']
    client.force_login(other.user)
    response = client.post('/api/hearthfront/me/avatar', {'file': upload(), 'player_id': player.pk})
    assert response.status_code == 400
    assert client.delete('/api/hearthfront/me/avatar').status_code == 200
    assert PlayerImage.objects.get(player=player).kind == 'avatar'
    assert Client().get(own).status_code == 200
    assert not PlayerImage.objects.filter(player=other).exists()


@pytest.mark.parametrize(
    'content,name',
    [
        (b'not an image', 'photo.png'),
        (b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', 'photo.png'),
        (b'GIF89a', 'photo.gif'),
    ],
)
def test_invalid_or_active_content_never_replaces_a_good_image(client, player, content, name):
    original = client.post('/api/hearthfront/me/avatar', {'file': upload()}).json()['avatar_url']
    bad = SimpleUploadedFile(name, content, content_type='image/png')
    response = client.post('/api/hearthfront/me/avatar', {'file': bad})
    assert response.status_code == 400 and response.json()['error']
    assert services.me(player)['avatar_url'] == original.removeprefix('http://testserver')
    assert PlayerImage.objects.filter(player=player).count() == 1


@pytest.mark.parametrize('size', [(4001, 4000), (8193, 1), (1000000, 1000000)])
def test_large_decoded_dimensions_and_decompression_bombs_are_rejected_before_allocation(client, size):
    response = client.post('/api/hearthfront/me/avatar', {'file': huge_png(*size)})
    assert response.status_code == 413 and response.json()['error']
    assert not PlayerImage.objects.exists()


def test_raw_upload_limits_multiple_files_and_malformed_bodies_fail_with_json(client):
    too_large = SimpleUploadedFile('large.png', b'x' * (profiles.MAX_UPLOAD_BYTES + 1), content_type='image/png')
    response = client.post('/api/hearthfront/me/avatar', {'file': too_large})
    assert response.status_code == 413 and response.json()['error']
    multiple = client.post('/api/hearthfront/me/avatar', {'file': [upload(), upload()]})
    assert multiple.status_code == 400 and multiple.json()['error']
    assert client.post('/api/hearthfront/me/avatar', {}).status_code == 400
    assert client.post('/api/hearthfront/me/avatar', b'{}', content_type='application/json').status_code == 415
    huge_field = client.post('/api/hearthfront/me/avatar', {'file': upload(), 'field': 'x' * 300_000})
    assert huge_field.status_code == 413 and huge_field.json()['error']
    assert not PlayerImage.objects.exists()


def test_animated_images_are_rejected(client):
    output = BytesIO()
    Image.new('RGB', (16, 16), 'red').save(
        output, format='WEBP', save_all=True, append_images=[Image.new('RGB', (16, 16), 'blue')], duration=100, loop=0
    )
    response = client.post(
        '/api/hearthfront/me/avatar',
        {'file': SimpleUploadedFile('animated.webp', output.getvalue(), content_type='image/webp')},
    )
    assert response.status_code == 400
    assert not PlayerImage.objects.exists()
