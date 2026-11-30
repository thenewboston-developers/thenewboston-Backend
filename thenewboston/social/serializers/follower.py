from rest_framework import serializers

from thenewboston.users.serializers.user import UserReadSerializer

from ..models import Follower


class FollowerReadSerializer(serializers.ModelSerializer):
    """
    A follower relationship, together with how the member who is asking stands to both of its members
    (see `FollowerViewSet.get_queryset()`; always `False` for visitors).
    """

    follower = UserReadSerializer(read_only=True)
    # The follower of the row follows the member who is asking
    follower_follows_self = serializers.BooleanField(read_only=True)
    following = UserReadSerializer(read_only=True)
    # The followed member of the row follows the member who is asking
    following_follows_self = serializers.BooleanField(read_only=True)
    # The member who is asking follows the follower of the row
    self_following = serializers.SerializerMethodField()
    # The member who is asking follows the followed member of the row
    self_follows_following = serializers.BooleanField(read_only=True)

    class Meta:
        model = Follower
        fields = (
            'created_date',
            'follower',
            'follower_follows_self',
            'following',
            'following_follows_self',
            'self_following',
            'self_follows_following',
            'id',
            'modified_date',
        )
        read_only_fields = fields

    def get_self_following(self, obj):
        """
        Determines if the currently logged-in user is following the specified user.

        This method is used when fetching followers of a user to check if the logged-in user
        is following each follower or not.
        """
        if hasattr(obj, 'self_following'):
            return obj.self_following
        request = self.context.get('request')
        if request and hasattr(request, 'user'):
            return Follower.objects.filter(follower=request.user, following_id=obj.follower_id).exists()
        return False


class FollowerCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Follower
        fields = ('following',)

    def create(self, validated_data):
        request = self.context.get('request')
        follower = super().create(
            {
                **validated_data,
                'follower': request.user,
            }
        )
        return follower

    def validate(self, data):
        request = self.context.get('request')

        if request.user == data['following']:
            raise serializers.ValidationError('You cannot follow yourself.')

        if Follower.objects.filter(follower=request.user, following=data['following']).exists():
            raise serializers.ValidationError('This relationship already exists.')

        return data

    def validate_follower(self, value):
        request = self.context.get('request')

        if value != request.user:
            raise serializers.ValidationError('You can only be the follower.')

        return value
