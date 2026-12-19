from rest_framework import serializers

from thenewboston.users.serializers.user import UserReadSerializer
from thenewboston.wallets.models import Wallet


class CurrencyBalanceSerializer(serializers.ModelSerializer):
    # Everything the member has of the currency: the wallet and the coins that wait in open orders
    balance = serializers.IntegerField(read_only=True, source='total_balance')
    owner = UserReadSerializer(read_only=True)
    rank = serializers.IntegerField(read_only=True)
    percentage = serializers.FloatField(read_only=True)
    # The part of the balance that waits in open orders
    reserved = serializers.IntegerField(read_only=True)

    class Meta:
        model = Wallet
        fields = ('owner', 'balance', 'rank', 'percentage', 'reserved')
