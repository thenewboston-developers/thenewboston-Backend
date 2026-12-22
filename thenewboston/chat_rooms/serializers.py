import re

from rest_framework import serializers

from thenewboston.currencies.models import Currency
from thenewboston.currencies.serializers.currency import CurrencyReadSerializer, CurrencyTinySerializer
from thenewboston.direct_messages.constants import MESSAGE_MAX_LENGTH
from thenewboston.direct_messages.serializers import ConversationUserSerializer
from thenewboston.general.utils.text import truncate_text
from thenewboston.social.serializers.popular_post import PopularPostOwnerSerializer
from thenewboston.social.utils.reactions import group_reactions, is_emoji
from thenewboston.users.serializers.user import UserReadSerializer, UserWithThumbnailSerializer

from .images import prepare_image
from .models import MessageReport, Room, RoomMessage, RoomMessageComment, RoomMessageImage, RoomRestriction
from .moderation import DURATIONS

GROUP_LIMIT = 50
MAX_ID = 2**63 - 1
MAX_MESSAGE_IMAGES = 10


class RoomSerializer(serializers.ModelSerializer):
    has_unread = serializers.BooleanField()
    is_member = serializers.BooleanField()
    member_count = serializers.IntegerField()

    class Meta:
        model = Room
        fields = ('id', 'kind', 'name', 'description', 'avatar', 'owner', 'member_count', 'is_member', 'has_unread')
        read_only_fields = fields


class AddMembersSerializer(serializers.Serializer):
    member_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=MAX_ID), max_length=GROUP_LIMIT - 1, allow_empty=False
    )


class ChannelProfileSerializer(serializers.Serializer):
    avatar = serializers.FileField(required=False, allow_null=True)
    description = serializers.CharField(required=False, allow_blank=True, max_length=500)

    def validate(self, data):
        if not data or self.initial_data.keys() - self.fields.keys():
            raise serializers.ValidationError('Only the description and image can be changed.')
        if data.get('avatar'):
            data['avatar'], _, _ = prepare_image(data['avatar'], avatar=True)
        return data


class RoomCreateSerializer(ChannelProfileSerializer):
    name = serializers.CharField(max_length=60)
    kind = serializers.ChoiceField(choices=Room.Kind.choices)
    member_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=MAX_ID), max_length=GROUP_LIMIT - 1, default=list
    )

    def validate(self, data):
        name = data['name']
        if data['kind'] == Room.Kind.CHANNEL:
            if data['member_ids']:
                raise serializers.ValidationError({'member_ids': 'Members join channels themselves.'})
            if not re.fullmatch('[a-z0-9][a-z0-9-]{0,38}[a-z0-9]', name) or name == 'general':
                raise serializers.ValidationError({'name': 'Choose another channel name.'})
            return super().validate(data)

        if 'avatar' in data or 'description' in data:
            raise serializers.ValidationError('Only channels can have a description or image.')
        if not name.isprintable():
            raise serializers.ValidationError({'name': 'Choose a group name without control characters.'})
        if not data['member_ids']:
            raise serializers.ValidationError({'member_ids': 'Select at least one other member.'})
        return data


class RoomImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = RoomMessageImage
        fields = ('id', 'image', 'width', 'height')
        read_only_fields = fields


class RoomMessageCommentSerializer(serializers.ModelSerializer):
    mentioned_users = UserReadSerializer(many=True, read_only=True)
    price_currency = CurrencyTinySerializer(read_only=True)
    sender = UserWithThumbnailSerializer(read_only=True)

    class Meta:
        model = RoomMessageComment
        fields = (
            'id',
            'client_id',
            'content',
            'created_date',
            'modified_date',
            'edited_date',
            'sender',
            'mentioned_users',
            'price_amount',
            'price_currency',
        )
        read_only_fields = fields


class PopularRoomMessageSerializer(serializers.ModelSerializer):
    """A channel post preview with the same fields as a popular #general post."""

    comment_count = serializers.IntegerField(read_only=True)
    content = serializers.SerializerMethodField()
    cover_image = serializers.SerializerMethodField()
    is_liked = serializers.BooleanField(read_only=True)
    like_count = serializers.IntegerField(read_only=True)
    owner = PopularPostOwnerSerializer(source='sender', read_only=True)

    class Meta:
        model = RoomMessage
        fields = ('comment_count', 'content', 'cover_image', 'created_date', 'id', 'is_liked', 'like_count', 'owner')
        read_only_fields = fields

    @staticmethod
    def get_content(message):
        return truncate_text(message.content)

    def get_cover_image(self, message):
        image = next(iter(message.images.all()), None)
        return {'thumbnail': None, **RoomImageSerializer(image, context=self.context).data} if image else None


class RoomMessageSerializer(serializers.ModelSerializer):
    comments = RoomMessageCommentSerializer(many=True, read_only=True)
    images = RoomImageSerializer(many=True)
    is_liked = serializers.SerializerMethodField()
    like_count = serializers.SerializerMethodField()
    reactions = serializers.SerializerMethodField()
    sender = ConversationUserSerializer()
    tip_amounts = serializers.SerializerMethodField()

    class Meta:
        model = RoomMessage
        fields = (
            'id',
            'created_date',
            'edited_date',
            'client_id',
            'content',
            'images',
            'sender',
            'comments',
            'is_liked',
            'like_count',
            'reactions',
            'tip_amounts',
        )
        read_only_fields = fields

    def get_is_liked(self, message):
        request = self.context.get('request')
        return bool(
            request
            and request.user.is_authenticated
            and any(like.user_id == request.user.pk for like in message.likes.all())
        )

    @staticmethod
    def get_like_count(message):
        return message.likes.count()

    @staticmethod
    def get_reactions(message):
        prefetched = getattr(message, '_prefetched_objects_cache', {}).get('reactions')
        reactions = prefetched if prefetched is not None else message.reactions.select_related('user')
        return group_reactions(reactions)

    def get_tip_amounts(self, message):
        totals = {}
        for comment in message.comments.all():
            if comment.price_amount is not None and comment.price_currency_id is not None:
                total = totals.setdefault(comment.price_currency_id, {'currency': comment.price_currency, 'total': 0})
                total['total'] += comment.price_amount
        return [
            {
                'currency': CurrencyReadSerializer(total['currency'], context=self.context).data,
                'total_amount': total['total'],
            }
            for total in totals.values()
        ]


class RoomCommentEditSerializer(serializers.Serializer):
    content = serializers.CharField(max_length=MESSAGE_MAX_LENGTH)
    mentioned_user_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=MAX_ID), max_length=50, required=False
    )


class RoomCommentCreateSerializer(RoomCommentEditSerializer):
    client_id = serializers.UUIDField(allow_null=True, required=False)
    price_amount = serializers.IntegerField(min_value=1, max_value=2**53 - 1, allow_null=True, required=False)
    price_currency = serializers.PrimaryKeyRelatedField(
        queryset=Currency.objects.all(),
        pk_field=serializers.IntegerField(min_value=1, max_value=MAX_ID),
        allow_null=True,
        required=False,
    )

    def validate(self, data):
        amount, currency = data.get('price_amount'), data.get('price_currency')
        if (amount is None) != (currency is None):
            raise serializers.ValidationError('Choose both an amount and a currency to send a tip.')
        if amount is not None and not data.get('client_id'):
            raise serializers.ValidationError({'client_id': 'A tip requires a client id.'})
        return data


class RoomReactionSerializer(serializers.Serializer):
    emoji = serializers.CharField(max_length=32)

    @staticmethod
    def validate_emoji(value):
        if not is_emoji(value):
            raise serializers.ValidationError('Choose one emoji.')
        return value


class ImageUploadSerializer(serializers.Serializer):
    image = serializers.ImageField()


class MessageEditSerializer(serializers.Serializer):
    # A message that is made of images can go without text. The views say so when one has neither.
    content = serializers.CharField(allow_blank=True, max_length=MESSAGE_MAX_LENGTH)


class MessageCreateSerializer(MessageEditSerializer):
    client_id = serializers.UUIDField(required=False, allow_null=True)
    content = serializers.CharField(allow_blank=True, default='', max_length=MESSAGE_MAX_LENGTH)
    image_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=MAX_ID), default=list, max_length=MAX_MESSAGE_IMAGES
    )

    def validate(self, data):
        if not data['content'] and not data['image_ids']:
            raise serializers.ValidationError({'content': 'This field may not be blank.'}, code='blank')
        if len(set(data['image_ids'])) != len(data['image_ids']):
            raise serializers.ValidationError({'image_ids': 'Each image can be listed only once.'})
        return data


class ReportSerializer(serializers.Serializer):
    details = serializers.CharField(allow_blank=True, default='', max_length=300)
    reason = serializers.ChoiceField(choices=MessageReport.Reason.choices)


class RestrictionSerializer(serializers.Serializer):
    # In seconds. Left out, a ban lasts until a moderator lifts it.
    duration = serializers.IntegerField(allow_null=True, default=None)
    kind = serializers.ChoiceField(choices=RoomRestriction.Kind.choices)
    reason = serializers.CharField(allow_blank=True, default='', max_length=200)
    user_id = serializers.IntegerField(min_value=1, max_value=MAX_ID)

    def validate(self, data):
        duration = data['duration']
        if duration is not None and duration not in DURATIONS:
            raise serializers.ValidationError({'duration': 'Choose 1 hour, 24 hours or 7 days.'})
        if duration is None and data['kind'] == RoomRestriction.Kind.MUTE:
            raise serializers.ValidationError({'duration': 'Choose how long the mute lasts.'})
        return data


class MarkReadSerializer(serializers.Serializer):
    message_id = serializers.IntegerField(min_value=1, max_value=MAX_ID)
