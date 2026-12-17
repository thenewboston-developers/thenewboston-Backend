from io import BytesIO
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from model_bakery import baker
from PIL import Image, PngImagePlugin

from thenewboston.general.utils import previews
from thenewboston.general.utils.previews import make_preview
from thenewboston.social.models import Post, PostImage
from thenewboston.social.tasks import generate_post_image_previews_task
from thenewboston.users.serializers.user import UserWithThumbnailSerializer
from thenewboston.users.tasks import generate_avatar_thumbnails_task


def make_image(size=(1600, 900), image_format='PNG', mode='RGB', **kwargs):
    # Noise, because a plain color is already smaller than any preview of it
    image = Image.effect_noise(size, 80).convert(mode)
    buffer = BytesIO()
    image.save(buffer, format=image_format, **kwargs)
    return buffer.getvalue()


def open_preview(preview):
    return Image.open(BytesIO(preview.file.read()))


@pytest.fixture(autouse=True)
def media_root(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


class TestMakePreview:
    def test_it_fits_the_box_and_reports_the_size_of_the_original(self):
        preview = make_preview(make_image(), max_size=400)

        assert (preview.width, preview.height) == (1600, 900)
        image = open_preview(preview)
        assert image.format == 'WEBP'
        assert image.size == (400, 225)

    def test_a_photo_taken_sideways_is_turned_upright(self):
        exif = Image.Exif()
        exif[0x0112] = 6
        preview = make_preview(make_image(image_format='JPEG', exif=exif), max_size=400)

        assert (preview.width, preview.height) == (900, 1600)
        assert open_preview(preview).size == (225, 400)

    def test_transparency_survives(self):
        image = Image.effect_noise((800, 800), 80).convert('RGBA')
        image.putpixel((0, 0), (0, 0, 0, 0))
        image.paste((0, 0, 0, 0), (0, 0, 400, 400))
        buffer = BytesIO()
        image.save(buffer, format='PNG')

        preview = open_preview(make_preview(buffer.getvalue(), max_size=200))

        assert preview.mode == 'RGBA'
        assert preview.getpixel((20, 20))[3] == 0
        assert preview.getpixel((180, 180))[3] == 255

    def test_a_print_color_profile_is_dropped_with_the_colors_it_is_for(self):
        for mode, expected in (('CMYK', None), ('RGB', b'profile')):
            data = make_image(image_format='JPEG', mode=mode, icc_profile=b'profile')
            preview = open_preview(make_preview(data, max_size=400))
            assert (preview.mode, preview.info.get('icc_profile')) == ('RGB', expected)

    def test_an_animation_is_left_as_it_is(self):
        frames = [Image.effect_noise((300, 200), 80) for _ in range(3)]
        buffer = BytesIO()
        frames[0].save(buffer, format='GIF', append_images=frames[1:], save_all=True)

        assert make_preview(buffer.getvalue(), max_size=100) == (None, 200, 300)

    def test_an_image_that_would_only_grow_or_exhaust_the_memory_gets_none(self, monkeypatch):
        tiny = Image.new('P', (1, 1))
        buffer = BytesIO()
        tiny.save(buffer, format='GIF')
        assert make_preview(buffer.getvalue(), max_size=400) == (None, 1, 1)

        monkeypatch.setattr(previews, 'MAX_PIXELS', 100)
        oversized = make_image((20, 10))
        # Turning it down must not cost the memory that the limit is there to save
        with patch.object(PngImagePlugin.PngImageFile, 'load') as load:
            assert make_preview(oversized, max_size=5) == (None, 10, 20)
        load.assert_not_called()

    def test_a_photo_that_comes_with_a_second_version_of_itself_gets_a_preview(self):
        photo, other = (Image.effect_noise((800, 600), 80).convert('RGB') for _ in range(2))
        buffer = BytesIO()
        photo.save(buffer, format='MPO', append_images=[other], save_all=True)

        assert open_preview(make_preview(buffer.getvalue(), max_size=400)).size == (400, 300)

    def test_deep_grayscale_is_left_as_it_is(self):
        buffer = BytesIO()
        Image.new('I;16', (300, 200), 30_000).save(buffer, format='PNG')

        assert make_preview(buffer.getvalue(), max_size=100) == (None, 200, 300)


@pytest.mark.django_db
class TestPostImagePreviews:
    @staticmethod
    def make_post_image(owner, data=None, **kwargs):
        file = ContentFile(make_image() if data is None else data, 'photo.png')
        kwargs.setdefault('post', baker.make(Post, owner=owner))
        return PostImage.objects.create(owner=owner, image=file, **kwargs)

    def test_posts_show_a_preview_and_its_size_once_it_is_made(self, api_client, bucky):
        post_image = self.make_post_image(bucky)
        url = f'/api/posts/{post_image.post_id}'
        (before,) = api_client.get(url).data['images']

        generate_post_image_previews_task()
        (after,) = api_client.get(url).data['images']

        assert before == {
            'height': None,
            'id': post_image.pk,
            'image': post_image.image.url,
            'preview': None,
            'width': None,
        }
        saved = PostImage.objects.get()
        assert after == {**before, 'height': 900, 'preview': saved.preview.url, 'width': 1600}
        with default_storage.open(saved.preview.name) as file:
            assert Image.open(file).size == (1200, 675)
        assert saved.modified_date == post_image.modified_date

    def test_a_replaced_image_never_shows_the_preview_of_the_old_one(self, api_client, bucky):
        post_image = self.make_post_image(bucky)
        generate_post_image_previews_task()
        post_image.refresh_from_db()
        old_preview = post_image.preview.name
        post_image.image = ContentFile(make_image((500, 1000)), 'other.png')
        post_image.save()

        assert api_client.get(f'/api/posts/{post_image.post_id}').data['images'][0]['preview'] is None
        generate_post_image_previews_task()

        post_image.refresh_from_db()
        assert post_image.preview.name != old_preview
        assert (post_image.width, post_image.height) == (500, 1000)

    def test_a_broken_file_is_tried_once_and_does_not_hold_up_the_others(self, bucky):
        good = self.make_post_image(bucky)
        broken = self.make_post_image(bucky, data=b'not an image')
        missing = self.make_post_image(bucky)
        default_storage.delete(missing.image.name)

        generate_post_image_previews_task()
        with patch.object(previews, 'make_preview') as retry:
            generate_post_image_previews_task()

        retry.assert_not_called()
        good.refresh_from_db()
        broken.refresh_from_db()
        assert good.preview
        assert not broken.preview

    @pytest.mark.parametrize('method', ('open', 'save'))
    @pytest.mark.parametrize(
        'error',
        (
            ClientError({'Error': {'Code': 'SlowDown', 'Message': 'Reduce your request rate.'}}, 'GetObject'),
            EndpointConnectionError(endpoint_url='s3'),
        ),
    )
    def test_trouble_with_the_storage_leaves_the_images_for_the_next_run(self, bucky, error, method):
        post_image = self.make_post_image(bucky)

        with patch.object(type(default_storage._wrapped or default_storage), method, side_effect=error):
            generate_post_image_previews_task()
        post_image.refresh_from_db()
        assert not post_image.preview_source

        generate_post_image_previews_task()
        post_image.refresh_from_db()
        assert post_image.preview

    def test_an_image_that_kills_the_worker_is_not_tried_again(self, bucky):
        post_image = self.make_post_image(bucky)

        with patch.object(previews, 'make_preview', side_effect=SystemExit), pytest.raises(SystemExit):
            generate_post_image_previews_task()

        post_image.refresh_from_db()
        assert post_image.preview_source == post_image.image.name
        assert not post_image.preview

    def test_images_that_are_not_part_of_a_post_wait(self, bucky):
        post_image = self.make_post_image(bucky, post=None)

        generate_post_image_previews_task()

        post_image.refresh_from_db()
        assert not post_image.preview_source


@pytest.mark.django_db
def test_avatars_get_a_thumbnail_that_a_new_avatar_retires(bucky, dmitry):
    bucky.avatar = ContentFile(make_image((600, 600)), 'me.png')
    bucky.save()

    generate_avatar_thumbnails_task()

    bucky.refresh_from_db()
    assert UserWithThumbnailSerializer(bucky).data['avatar_thumbnail'] == bucky.avatar_thumbnail.url
    with default_storage.open(bucky.avatar_thumbnail.name) as file:
        assert Image.open(file).size == (128, 128)
    assert UserWithThumbnailSerializer(dmitry).data['avatar_thumbnail'] is None

    bucky.avatar = ContentFile(make_image((600, 600)), 'new.png')
    bucky.save()
    assert UserWithThumbnailSerializer(bucky).data['avatar_thumbnail'] is None
    bucky.avatar = ''
    bucky.save()
    assert UserWithThumbnailSerializer(bucky).data['avatar_thumbnail'] is None


@pytest.mark.django_db
def test_removing_an_avatar_removes_its_thumbnail(authenticated_api_client, bucky):
    bucky.avatar = ContentFile(make_image((600, 600)), 'me.png')
    bucky.save()
    generate_avatar_thumbnails_task()
    bucky.refresh_from_db()
    thumbnail = bucky.avatar_thumbnail.name
    assert default_storage.exists(thumbnail)

    response = authenticated_api_client.patch(f'/api/users/{bucky.pk}', {'avatar': ''}, format='multipart')

    assert response.status_code == 200
    bucky.refresh_from_db()
    assert (bucky.avatar, bucky.avatar_thumbnail, bucky.avatar_thumbnail_source) == ('', '', '')
    assert not default_storage.exists(thumbnail)
