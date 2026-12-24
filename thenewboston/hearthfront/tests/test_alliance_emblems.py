"""Emblems share profile image safeguards and can be managed by every member."""

from io import BytesIO
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from PIL import Image, PngImagePlugin

from thenewboston.hearthfront import alliances, profiles, services
from thenewboston.hearthfront.alliance_models import AllianceEmblem
from thenewboston.hearthfront.tests.helpers import create_player
from thenewboston.hearthfront.tests.test_profile_images import huge_png, upload

pytestmark = pytest.mark.django_db


@pytest.fixture
def company():
    founder, member, outsider = [
        create_player(name, 'Emblem!Upload!953') for name in ('EmblemFounder', 'EmblemMember', 'EmblemOutsider')
    ]
    alliance = alliances.create(founder, 'Emblem company')['alliance']['id']
    request = alliances.request_join(member, alliance)['request']
    alliances.resolve_request(founder, alliance, request['id'], 'accept')
    return alliance, founder, member, outsider


@pytest.fixture
def client(company):
    client = Client()
    client.force_login(company[2].user)
    return client


def test_member_upload_normalizes_and_serves_versioned_public_emblem(client, company):
    alliance_id, founder, member, outsider = company
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text('Comment', 'PRIVATE-METADATA')
    response = client.post(f'/api/hearthfront/alliances/{alliance_id}/emblem', {'file': upload(pnginfo=metadata)})
    assert response.status_code == 200, response.content
    url = response.json()['alliance']['emblem_url']
    stored = AllianceEmblem.objects.get(alliance_id=alliance_id)
    assert (stored.width, stored.height) == (512, 512)
    assert str(stored.version) in url and len(stored.content) <= 512 * 1024
    public = Client().get(url)
    assert public.status_code == 200 and public.content == bytes(stored.content)
    assert public['Content-Type'] == 'image/webp' and public['X-Content-Type-Options'] == 'nosniff'
    assert 'immutable' in public['Cache-Control'] and b'PRIVATE-METADATA' not in public.content
    with Image.open(BytesIO(public.content)) as image:
        assert image.format == 'WEBP' and image.size == (512, 512)
        assert not image.getexif() and 'icc_profile' not in image.info
    assert Client().get(url, HTTP_IF_NONE_MATCH=public['ETag']).status_code == 304
    head = Client().head(url)
    assert head.status_code == 200 and head.content == b''
    assert int(head['Content-Length']) == len(public.content)
    assert alliances.overview(outsider)['alliances'][0]['emblem_url'] == url.removeprefix('http://testserver')
    assert alliances.detail(founder, alliance_id)['alliance']['emblem_url'] == url.removeprefix('http://testserver')
    assert response.json()['alliance']['events'][0]['kind'] == 'emblem_updated'
    assert response.json()['alliance']['events'][0]['actor_id'] == member.pk


def test_any_member_can_replace_remove_and_empty_alliance_keeps_emblem(client, company):
    alliance_id, founder, member, _ = company
    endpoint = f'/api/hearthfront/alliances/{alliance_id}/emblem'
    first = client.post(endpoint, {'file': upload()}).json()['alliance']['emblem_url']
    client.force_login(founder.user)
    second = client.post(endpoint, {'file': upload('JPEG')}).json()['alliance']['emblem_url']
    assert first != second
    assert AllianceEmblem.objects.filter(alliance_id=alliance_id).count() == 1
    assert Client().get(first).status_code == 404
    alliances.leave(member, alliance_id)
    alliances.leave(founder, alliance_id)
    assert Client().get(second).status_code == 200
    assert client.delete(endpoint).status_code == 403
    alliances.request_join(founder, alliance_id)
    removed = client.delete(endpoint)
    assert removed.status_code == 200 and removed.json()['alliance']['emblem_url'] is None
    assert Client().get(second).status_code == 404
    assert client.delete(endpoint).status_code == 200


def test_emblem_mutations_require_authentication_csrf_and_membership(company):
    alliance_id, founder, member, outsider = company
    endpoint = f'/api/hearthfront/alliances/{alliance_id}/emblem'
    anonymous = Client()
    assert anonymous.post(endpoint, {'file': upload()}).status_code == 401
    assert anonymous.delete(endpoint).status_code == 401
    client = Client(enforce_csrf_checks=True)
    client.force_login(member.user)
    assert client.post(endpoint, {'file': upload()}).status_code == 403
    token = client.get('/api/hearthfront/csrf').json()['csrfToken']
    assert client.post(endpoint, {'file': upload()}, HTTP_X_CSRFTOKEN=token).status_code == 200
    assert client.delete(endpoint).status_code == 403
    assert client.delete(endpoint, HTTP_X_CSRFTOKEN=token).status_code == 200
    client.force_login(outsider.user)
    token = client.get('/api/hearthfront/csrf').json()['csrfToken']
    with patch('thenewboston.hearthfront.profiles.normalize_image') as normalize:
        assert client.post(endpoint, {'file': upload()}, HTTP_X_CSRFTOKEN=token).status_code == 403
    normalize.assert_not_called()
    assert client.delete(endpoint, HTTP_X_CSRFTOKEN=token).status_code == 403


@pytest.mark.parametrize(
    'content', [b'not an image', b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', b'GIF89a']
)
def test_invalid_upload_cannot_replace_existing_emblem(client, company, content):
    endpoint = f'/api/hearthfront/alliances/{company[0]}/emblem'
    original = client.post(endpoint, {'file': upload()}).json()['alliance']['emblem_url']
    bad = SimpleUploadedFile('emblem.png', content, content_type='image/png')
    response = client.post(endpoint, {'file': bad})
    assert response.status_code == 400
    assert alliances.detail(company[1], company[0])['alliance']['emblem_url'] == original.removeprefix(
        'http://testserver'
    )


def test_emblem_upload_limits_files_dimensions_animation_and_fields(client, company):
    endpoint = f'/api/hearthfront/alliances/{company[0]}/emblem'
    oversized = SimpleUploadedFile('large.png', b'x' * (profiles.MAX_UPLOAD_BYTES + 1), content_type='image/png')
    assert client.post(endpoint, {'file': oversized}).status_code == 413
    assert client.post(endpoint, {'file': huge_png(4001, 4000)}).status_code == 413
    assert client.post(endpoint, {'file': [upload(), upload()]}).status_code == 400
    assert client.post(endpoint, {'file': upload(), 'alliance_id': company[0]}).status_code == 400
    assert client.post(endpoint, {}).status_code == 400
    assert client.post(endpoint, {}, content_type='application/json').status_code == 415
    output = BytesIO()
    Image.new('RGB', (16, 16), 'red').save(
        output, format='WEBP', save_all=True, append_images=[Image.new('RGB', (16, 16), 'blue')], duration=100, loop=0
    )
    animated = SimpleUploadedFile('animated.webp', output.getvalue(), content_type='image/webp')
    assert client.post(endpoint, {'file': animated}).status_code == 400
    assert not AllianceEmblem.objects.exists()


def test_membership_is_rechecked_after_image_decoding(company):
    alliance_id, _, member, _ = company
    normalize = profiles.normalize_image

    def leave_during_decode(file, kind):
        image = normalize(file, kind)
        alliances.leave(member, alliance_id)
        return image

    with patch('thenewboston.hearthfront.profiles.normalize_image', side_effect=leave_during_decode):
        with pytest.raises(services.GameError, match='belong'):
            alliances.save_emblem(member, alliance_id, upload())
    assert not AllianceEmblem.objects.exists()
