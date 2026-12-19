from rest_framework import serializers

from thenewboston.currencies.models import Currency
from thenewboston.currencies.serializers.currency import CurrencyTinySerializer
from thenewboston.users.serializers.user import UserReadSerializer

DIRECTION_IN = 'in'
DIRECTION_OUT = 'out'


class WalletActivityParamsSerializer(serializers.Serializer):
    currency = serializers.PrimaryKeyRelatedField(queryset=Currency.objects.all())
    # Optional: only what came in, or only what went out
    direction = serializers.ChoiceField(choices=(DIRECTION_IN, DIRECTION_OUT), required=False)


class WalletActivityTradeSerializer(serializers.Serializer):
    # The price of one coin of the primary currency, in the secondary currency
    price = serializers.IntegerField()
    primary_currency = CurrencyTinySerializer()
    # Coins of the primary currency that changed hands
    quantity = serializers.IntegerField()
    secondary_currency = CurrencyTinySerializer()
    # What the member did: `buy` or `sell`
    side = serializers.CharField()


class WalletActivitySerializer(serializers.Serializer):
    # In coins of the requested currency: positive when they came in, negative when they went out
    amount = serializers.IntegerField()
    comment_id = serializers.IntegerField(allow_null=True)
    content = serializers.CharField(allow_null=True)
    counterparty = UserReadSerializer(allow_null=True)
    currency = serializers.IntegerField()
    direct_message_id = serializers.IntegerField(required=False)
    id = serializers.CharField()  # noqa: A003
    # `transfer`, `trade`, `mint`, `deposit` or `withdrawal`
    kind = serializers.CharField()
    post_id = serializers.IntegerField(allow_null=True)
    timestamp = serializers.DateTimeField()
    trade = WalletActivityTradeSerializer(allow_null=True)
