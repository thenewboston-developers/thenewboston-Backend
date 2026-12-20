from django.contrib.auth import get_user_model
from django.db import transaction
from rest_framework import serializers

from thenewboston.exchange.models import AssetPair
from thenewboston.general.utils.image import process_image, validate_image_dimensions
from thenewboston.users.serializers.user import UserReadSerializer

from ..models import Currency
from ..utils.currency import get_default_currency

User = get_user_model()


class CurrencyReadSerializer(serializers.ModelSerializer):
    owner = UserReadSerializer(read_only=True)

    class Meta:
        model = Currency
        fields = '__all__'


class CurrencyWithStatsSerializer(CurrencyReadSerializer):
    """A currency together with its figures, see `with_stats()` of the currency view."""

    # The trading desk where the currency is traded against the default currency
    asset_pair_id = serializers.IntegerField(allow_null=True, read_only=True)
    # The lowest price somebody sells a coin for and the highest price somebody offers for one, in the default
    # currency. `None` when nobody sells or nobody offers
    best_ask = serializers.IntegerField(allow_null=True, read_only=True)
    best_bid = serializers.IntegerField(allow_null=True, read_only=True)
    # Members who have coins, in their wallet or waiting in an open order
    holder_count = serializers.IntegerField(read_only=True)
    last_trade_date = serializers.DateTimeField(allow_null=True, read_only=True)
    # The last trade price of one coin in the default currency, `None` until the first trade
    price = serializers.IntegerField(allow_null=True, read_only=True)
    total_minted = serializers.IntegerField(read_only=True)
    # What the member who is asking has of the currency, `None` without a wallet (and for visitors)
    user_balance = serializers.IntegerField(allow_null=True, read_only=True)
    # The coins of the member that wait in open orders: they have left the wallet, but still belong to the member
    user_reserved = serializers.IntegerField(allow_null=True, read_only=True)


class CurrencyDetailSerializer(CurrencyWithStatsSerializer):
    """A single currency, which also says how its coins are used, see `with_transfer_stats()` of the currency view."""

    # How often coins were sent from one member to another in public, with a post or as a tip on one
    transfer_count = serializers.IntegerField(read_only=True)
    # The coins that were sent that way
    transfer_volume = serializers.IntegerField(read_only=True)


class CurrencyTinySerializer(serializers.ModelSerializer):
    logo = serializers.ImageField(read_only=True)

    class Meta:
        model = Currency
        fields = ('id', 'logo', 'ticker')


class CurrencyWriteSerializer(serializers.ModelSerializer):
    logo = serializers.ImageField(required=True)

    class Meta:
        model = Currency
        fields = '__all__'
        read_only_fields = (
            'created_date',
            'modified_date',
            'owner',
        )

    def create(self, validated_data):
        request = self.context.get('request')

        if logo := validated_data.get('logo'):
            validated_data['logo'] = process_image(logo)

        with transaction.atomic():
            currency = super().create({**validated_data, 'owner': request.user})
            default_currency = get_default_currency()
            AssetPair.objects.create(primary_currency=currency, secondary_currency=default_currency)

        return currency

    def update(self, instance, validated_data):
        allowed_fields = {
            'description',
            'discord_username',
            'facebook_username',
            'github_username',
            'instagram_username',
            'linkedin_username',
            'logo',
            'pinterest_username',
            'reddit_username',
            'tiktok_username',
            'twitch_username',
            'x_username',
            'youtube_username',
        }
        validated_data = {k: v for k, v in validated_data.items() if k in allowed_fields}

        if logo := validated_data.get('logo'):
            validated_data['logo'] = process_image(logo)

        return super().update(instance, validated_data)

    def validate_domain(self, value):
        request = self.context.get('request')

        if value and not request.user.is_staff:
            raise serializers.ValidationError('Only staff users can create external currencies (with domains).')

        return value

    @staticmethod
    def validate_logo(value):
        is_valid, error_message = validate_image_dimensions(value, 512, 512)
        if not is_valid:
            raise serializers.ValidationError(error_message)

        # Reset file position to the beginning after validation since Image.open() moves it to the end
        value.seek(0)
        return value

    @staticmethod
    def validate_ticker(value):
        if not value.isupper() or not value.isalpha():
            raise serializers.ValidationError('Ticker must contain only uppercase letters.')
        return value
