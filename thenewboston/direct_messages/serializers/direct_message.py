from rest_framework import serializers

from ..constants import MESSAGE_MAX_LENGTH, MESSAGES_MAX_PAGE_SIZE, MESSAGES_PAGE_SIZE
from ..models import DirectMessage

MAX_ID = 2**63 - 1


class DirectMessageReadSerializer(serializers.ModelSerializer):
    class Meta:
        model = DirectMessage
        fields = ('client_id', 'content', 'conversation', 'created_date', 'edited_date', 'id', 'sender')
        read_only_fields = fields


class DirectMessageUpdateSerializer(serializers.Serializer):
    content = serializers.CharField(max_length=MESSAGE_MAX_LENGTH)


class DirectMessageWriteSerializer(serializers.Serializer):
    client_id = serializers.UUIDField(allow_null=True, required=False)
    content = serializers.CharField(max_length=MESSAGE_MAX_LENGTH)


class MessagePageSerializer(serializers.Serializer):
    """Which messages of a conversation to read: the latest ones, or the ones before a message that is known."""

    before = serializers.IntegerField(max_value=MAX_ID, min_value=1, required=False)
    limit = serializers.IntegerField(default=MESSAGES_PAGE_SIZE, max_value=MESSAGES_MAX_PAGE_SIZE, min_value=1)


class ReadReceiptSerializer(serializers.Serializer):
    # The newest message the reader has in front of them. Left out, everything written so far counts as read.
    message_id = serializers.IntegerField(allow_null=True, max_value=MAX_ID, min_value=1, required=False)
