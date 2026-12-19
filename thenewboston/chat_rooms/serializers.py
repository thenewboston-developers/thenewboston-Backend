import re

from rest_framework import serializers

from thenewboston.direct_messages.constants import MESSAGE_MAX_LENGTH
from thenewboston.direct_messages.serializers import ConversationUserSerializer

from .models import Room, RoomMessage

GROUP_LIMIT = 50
MAX_ID = 2**63 - 1


class RoomSerializer(serializers.ModelSerializer):
    has_unread = serializers.BooleanField()
    is_member = serializers.BooleanField()
    member_count = serializers.IntegerField()

    class Meta:
        model = Room
        fields = ('id', 'kind', 'name', 'owner', 'member_count', 'is_member', 'has_unread')
        read_only_fields = fields


class AddMembersSerializer(serializers.Serializer):
    member_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=MAX_ID), max_length=GROUP_LIMIT - 1, allow_empty=False
    )


class RoomCreateSerializer(serializers.Serializer):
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
        else:
            if not name.isprintable():
                raise serializers.ValidationError({'name': 'Choose a group name without control characters.'})
            if not data['member_ids']:
                raise serializers.ValidationError({'member_ids': 'Select at least one other member.'})
        return data


class RoomMessageSerializer(serializers.ModelSerializer):
    sender = ConversationUserSerializer()

    class Meta:
        model = RoomMessage
        fields = ('id', 'created_date', 'edited_date', 'client_id', 'content', 'sender')
        read_only_fields = fields


class MessageEditSerializer(serializers.Serializer):
    content = serializers.CharField(max_length=MESSAGE_MAX_LENGTH)


class MessageCreateSerializer(MessageEditSerializer):
    client_id = serializers.UUIDField(required=False, allow_null=True)


class MarkReadSerializer(serializers.Serializer):
    message_id = serializers.IntegerField(min_value=1, max_value=MAX_ID)
