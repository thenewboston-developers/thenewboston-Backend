from rest_framework import serializers

from thenewboston.general.serializers import PreviewField
from thenewboston.general.utils.text import truncate_text
from thenewboston.users.models import User

from .post_image import PostImageReadSerializer
from ..models import Post


class PopularPostOwnerSerializer(serializers.ModelSerializer):
    avatar_thumbnail = PreviewField(image_field='avatar')

    class Meta:
        model = User
        fields = ('avatar', 'avatar_thumbnail', 'id', 'username')
        read_only_fields = fields


class PopularPostSerializer(serializers.ModelSerializer):
    """What a link to a post needs. The post itself is loaded when the link is followed."""

    comment_count = serializers.IntegerField(read_only=True)
    content = serializers.SerializerMethodField()
    cover_image = serializers.SerializerMethodField()
    is_liked = serializers.BooleanField(read_only=True)
    like_count = serializers.IntegerField(read_only=True)
    owner = PopularPostOwnerSerializer(read_only=True)

    class Meta:
        model = Post
        fields = ('comment_count', 'content', 'cover_image', 'created_date', 'id', 'is_liked', 'like_count', 'owner')
        read_only_fields = fields

    @staticmethod
    def get_content(post):
        return truncate_text(post.content)

    def get_cover_image(self, post):
        image = next(iter(post.images.all()), None)
        return PostImageReadSerializer(image, context=self.context).data if image else None
