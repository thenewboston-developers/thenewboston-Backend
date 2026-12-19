from rest_framework import serializers

from thenewboston.currencies.models import Currency
from thenewboston.currencies.serializers.currency import CurrencyTinySerializer

from ..constants import MESSAGE_MAX_LENGTH, MESSAGES_MAX_PAGE_SIZE, MESSAGES_PAGE_SIZE
from ..models import DirectMessage

MAX_ID = 2**63 - 1


class DirectMessageReadSerializer(serializers.ModelSerializer):
    price_currency = CurrencyTinySerializer(read_only=True)

    class Meta:
        model = DirectMessage
        fields = (
            'client_id',
            'content',
            'conversation',
            'created_date',
            'edited_date',
            'id',
            'price_amount',
            'price_currency',
            'sender',
        )
        read_only_fields = fields


class DirectMessageUpdateSerializer(serializers.Serializer):
    content = serializers.CharField(max_length=MESSAGE_MAX_LENGTH)


class DirectMessageWriteSerializer(serializers.Serializer):
    client_id = serializers.UUIDField(allow_null=True, required=False)
    content = serializers.CharField(allow_blank=True, default='', max_length=MESSAGE_MAX_LENGTH)
    # The client must be able to display and retry this exact integer.
    price_amount = serializers.IntegerField(min_value=1, max_value=2**53 - 1, required=False)
    price_currency = serializers.PrimaryKeyRelatedField(
        queryset=Currency.objects.all(),
        pk_field=serializers.IntegerField(min_value=1, max_value=MAX_ID),
        required=False,
    )

    def validate(self, attrs):
        if 'price_amount' in attrs or 'price_currency' in attrs:
            if 'price_amount' not in attrs or 'price_currency' not in attrs:
                raise serializers.ValidationError('Choose both an amount and a currency to send coins.')
            if not attrs.get('client_id'):
                raise serializers.ValidationError({'client_id': 'A transfer requires a client id.'})
        elif not attrs['content']:
            raise serializers.ValidationError({'content': 'This field may not be blank.'})
        return attrs


class MessagePageSerializer(serializers.Serializer):
    """Which messages of a conversation to read: the latest ones, or the ones before a message that is known."""

    before = serializers.IntegerField(max_value=MAX_ID, min_value=1, required=False)
    limit = serializers.IntegerField(default=MESSAGES_PAGE_SIZE, max_value=MESSAGES_MAX_PAGE_SIZE, min_value=1)


class ReadReceiptSerializer(serializers.Serializer):
    # The newest message the reader has in front of them. Left out, everything written so far counts as read.
    message_id = serializers.IntegerField(allow_null=True, max_value=MAX_ID, min_value=1, required=False)
