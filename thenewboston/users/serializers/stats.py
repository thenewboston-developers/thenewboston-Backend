from django.contrib.auth import get_user_model
from rest_framework import serializers

User = get_user_model()


class StatsSerializer(serializers.ModelSerializer):
    """What the top of a profile shows about its member (see `StatsAPIView`, which reads the counts and the flags)."""

    default_wallet_balance = serializers.IntegerField(read_only=True)
    followers_count = serializers.IntegerField(read_only=True)
    # The member follows the member who is asking
    follows_self = serializers.BooleanField(read_only=True)
    following_count = serializers.IntegerField(read_only=True)
    is_online = serializers.BooleanField(read_only=True)
    # The posts the member wrote. What other members sent them is on their profile too, but is not theirs
    posts_count = serializers.IntegerField(read_only=True)
    # The member who is asking follows the member
    self_following = serializers.BooleanField(read_only=True)

    class Meta:
        model = User
        fields = (
            'id',
            'date_joined',
            'default_wallet_balance',
            'followers_count',
            'following_count',
            'follows_self',
            'is_online',
            'posts_count',
            'self_following',
        )
        read_only_fields = fields
