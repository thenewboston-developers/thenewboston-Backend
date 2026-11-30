from rest_framework import serializers

from thenewboston.users.serializers.user import UserReadSerializer

from ..models import Follower, PostLike


class PostLikeReadSerializer(serializers.ModelSerializer):
    self_following = serializers.SerializerMethodField()
    user = UserReadSerializer(read_only=True)

    class Meta:
        model = PostLike
        fields = ('id', 'user', 'created_date', 'self_following')
        read_only_fields = fields

    def get_self_following(self, obj):
        """Whether the requesting user follows the user who liked the post, so a list of likes can offer to follow."""
        if hasattr(obj, 'self_following'):
            return obj.self_following

        request = self.context.get('request')

        if not request or not request.user.is_authenticated or request.user.pk == obj.user_id:
            return False

        return Follower.objects.filter(follower_id=request.user.pk, following_id=obj.user_id).exists()


class PostLikeWriteSerializer(serializers.ModelSerializer):
    class Meta:
        model = PostLike
        fields = ('post',)

    def create(self, validated_data):
        request = self.context.get('request')
        return super().create(
            {
                **validated_data,
                'user': request.user,
            }
        )
