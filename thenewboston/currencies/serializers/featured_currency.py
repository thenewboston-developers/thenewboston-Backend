from rest_framework import serializers

from .currency import CurrencyWithStatsSerializer
from ..models import FeaturedCurrency


class FeaturedCurrencySerializer(serializers.ModelSerializer):
    """A currency on show: the currency with its figures and the words it is presented with."""

    currency = CurrencyWithStatsSerializer(read_only=True)

    class Meta:
        model = FeaturedCurrency
        fields = (
            'accent_color',
            'currency',
            'description',
            'headline',
            'id',
            'link_label',
            'link_url',
            'note',
            'position',
        )
