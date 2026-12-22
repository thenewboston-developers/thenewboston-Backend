import re

from rest_framework import serializers

from thenewboston.direct_messages.constants import MESSAGE_MAX_LENGTH
from thenewboston.direct_messages.serializers import ConversationUserSerializer

from .images import prepare_image
from .models import MessageReport, Room, RoomMessage, RoomMessageImage, RoomRestriction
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


class RoomMessageSerializer(serializers.ModelSerializer):
    images = RoomImageSerializer(many=True)
    sender = ConversationUserSerializer()

    class Meta:
        model = RoomMessage
        fields = ('id', 'created_date', 'edited_date', 'client_id', 'content', 'images', 'sender')
        read_only_fields = fields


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
