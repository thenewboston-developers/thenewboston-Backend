from django.contrib.auth import get_user_model
from rest_framework import serializers

from thenewboston.general.serializers import BaseModelSerializer, PreviewField

from .currency import CurrencyTinySerializer
from ..models import Currency

KIND_MINT = 'mint'
KIND_TRADE = 'trade'
KIND_TRANSFER = 'transfer'
KINDS = (KIND_MINT, KIND_TRADE, KIND_TRANSFER)

SIDE_BUY = 'buy'
SIDE_SELL = 'sell'


class CurrencyActivityParamsSerializer(serializers.Serializer):
    currency = serializers.PrimaryKeyRelatedField(queryset=Currency.objects.all())
    # Optional: only the records of one kind
    kind = serializers.ChoiceField(choices=KINDS, required=False)


class CurrencyActivityUserSerializer(BaseModelSerializer):
    """As much of a member as a line of the activity shows."""

    avatar_thumbnail = PreviewField(image_field='avatar')

    class Meta:
        model = get_user_model()
        fields = ('avatar', 'avatar_thumbnail', 'id', 'username')


class CurrencyActivitySerializer(serializers.Serializer):
    # Coins of the currency that moved, or that were minted
    amount = serializers.IntegerField()
    # The comment that carried a tip
    comment_id = serializers.IntegerField(allow_null=True)
    # The start of what the post or the comment says
    content = serializers.CharField(allow_null=True)
    id = serializers.CharField()  # noqa: A003
    # `mint`, `trade` or `transfer`
    kind = serializers.CharField()
    # The post that sent the coins, or the post that was tipped
    post_id = serializers.IntegerField(allow_null=True)
    # A trade: what one coin went for, and the currency it was paid in
    price = serializers.IntegerField(allow_null=True)
    price_currency = CurrencyTinySerializer(allow_null=True)
    # Who the coins went to: the buyer of a trade, the member who received them, or the owner who minted them
    recipient = CurrencyActivityUserSerializer()
    # Who the coins came from: the seller of a trade or the member who sent them. Minted coins come from nobody
    sender = CurrencyActivityUserSerializer(allow_null=True)
    # A trade: `buy` when the buyer accepted an offer to sell, `sell` when the seller accepted an offer to buy
    side = serializers.CharField(allow_null=True)
    timestamp = serializers.DateTimeField()
