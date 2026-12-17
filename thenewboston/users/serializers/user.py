from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ObjectDoesNotExist
from django.utils import timezone
from rest_framework import serializers

from thenewboston.general.constants import DEFAULT_INVITATION_LIMIT, INVITE_SYSTEM_ENABLED
from thenewboston.general.serializers import BaseModelSerializer, PreviewField
from thenewboston.general.utils.image import process_image, validate_image_max_dimensions
from thenewboston.invitations.models import Invitation, InvitationLimit

from ..models import UserAgreement
from ..validators import username_validator

User = get_user_model()


class UserDirectorySerializer(BaseModelSerializer):
    avatar_thumbnail = PreviewField(image_field='avatar')
    is_online = serializers.BooleanField(read_only=True)

    class Meta:
        model = User
        fields = ('id', 'username', 'avatar', 'avatar_thumbnail', 'is_online')


class UserDiscoverySerializer(BaseModelSerializer):
    class Meta:
        model = User
        fields = ('id', 'username', 'avatar', 'bio')


class UserReadSerializer(BaseModelSerializer):
    connect_five_elo = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            'avatar',
            'banner',
            'bio',
            'connect_five_elo',
            'discord_username',
            'facebook_username',
            'github_username',
            'id',
            'instagram_username',
            'is_staff',
            'linkedin_username',
            'pinterest_username',
            'reddit_username',
            'tiktok_username',
            'twitch_username',
            'username',
            'x_username',
            'youtube_username',
        )

    @staticmethod
    def get_connect_five_elo(obj):
        try:
            return obj.connect_five_stats.elo
        except ObjectDoesNotExist:
            return None


class UserWithThumbnailSerializer(UserReadSerializer):
    """For lists that show many small avatars at once, such as posts with their comments."""

    avatar_thumbnail = PreviewField(image_field='avatar')

    class Meta(UserReadSerializer.Meta):
        fields = (*UserReadSerializer.Meta.fields, 'avatar_thumbnail')


class UserUpdateSerializer(BaseModelSerializer):
    class Meta:
        model = User
        fields = (
            'avatar',
            'banner',
            'bio',
            'discord_username',
            'facebook_username',
            'github_username',
            'instagram_username',
            'linkedin_username',
            'pinterest_username',
            'reddit_username',
            'tiktok_username',
            'twitch_username',
            'x_username',
            'youtube_username',
        )

    def update(self, instance, validated_data):
        request = self.context.get('request')

        if request and 'avatar' in request.data:
            avatar_value = request.data.get('avatar')

            if avatar_value == '':
                # User explicitly sent empty string to clear avatar
                instance.avatar.delete(save=False)
                instance.avatar = ''
                instance.avatar_thumbnail.delete(save=False)
                instance.avatar_thumbnail = ''
                instance.avatar_thumbnail_source = ''
                validated_data.pop('avatar', None)
            elif 'avatar' in validated_data and validated_data['avatar']:
                validated_data['avatar'] = process_image(validated_data['avatar'])

        if request and 'banner' in request.data:
            banner_value = request.data.get('banner')

            if banner_value == '':
                # User explicitly sent empty string to clear banner
                instance.banner.delete(save=False)
                instance.banner = ''
                validated_data.pop('banner', None)
            elif 'banner' in validated_data and validated_data['banner']:
                validated_data['banner'] = process_image(validated_data['banner'])

        return super().update(instance, validated_data)

    @staticmethod
    def validate_banner(value):
        if value:
            is_valid, error_message = validate_image_max_dimensions(value, max_width=1920, max_height=1080)
            if not is_valid:
                raise serializers.ValidationError(error_message)

            # Reset file position to the beginning after validation since Image.open() moves it to the end
            value.seek(0)

        return value


class UserWriteSerializer(BaseModelSerializer):
    agree_to_terms = serializers.BooleanField(write_only=True)
    invitation_code = serializers.CharField(write_only=True, required=False, allow_blank=True)
    password = serializers.CharField(validators=[validate_password], write_only=True)

    class Meta:
        model = User
        fields = ('agree_to_terms', 'invitation_code', 'password', 'username')

    def create(self, validated_data):
        validated_data.pop('agree_to_terms')
        invitation_code = validated_data.pop('invitation_code', None)
        password = validated_data.pop('password')
        username = validated_data.get('username')

        if INVITE_SYSTEM_ENABLED:
            if not invitation_code:
                raise serializers.ValidationError('Invitation code is required')

            invitation = Invitation.objects.filter(code=invitation_code, recipient__isnull=True).first()

            if not invitation:
                raise serializers.ValidationError('Invalid or used invitation code')

        user = User.objects.create_user(username=username, password=password)
        current_time = timezone.now()
        UserAgreement.objects.create(user=user, terms_agreed_at=current_time, privacy_policy_agreed_at=current_time)

        if INVITE_SYSTEM_ENABLED and invitation_code:
            invitation.recipient = user
            invitation.save()
            inviter_limit = InvitationLimit.objects.filter(owner=invitation.owner).first()

            if inviter_limit:
                recipient_limit = max(inviter_limit.amount - 1, 0)
            else:
                recipient_limit = DEFAULT_INVITATION_LIMIT - 1

            InvitationLimit.objects.create(owner=user, amount=recipient_limit)
        elif not INVITE_SYSTEM_ENABLED:
            # Create default invitation limit for new users even when invite system is disabled
            InvitationLimit.objects.create(owner=user, amount=DEFAULT_INVITATION_LIMIT)

        return user

    @staticmethod
    def validate_agree_to_terms(value):
        if not value:
            raise serializers.ValidationError('You must agree to the terms and conditions and privacy policy.')
        return value

    @staticmethod
    def validate_username(value):
        username_validator(value)

        if User.objects.filter(username__iexact=value).exists():
            raise serializers.ValidationError('A user with this username already exists.')

        return value
