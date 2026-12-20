from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator, URLValidator
from django.db import models

from thenewboston.general.models import CreatedModified

# The showcase has room for this many currencies, the rest wait for a place
MAX_FEATURED_CURRENCIES = 6


class FeaturedCurrency(CreatedModified):
    """
    A currency that the currencies page puts on show. Which currencies are shown, in which order and with which
    words is decided here (in the admin), how the showcase looks is up to the frontend.
    """

    accent_color = models.CharField(
        blank=True,
        help_text='The color of the highlights, as in #d4ed92. Without one the highlights are white.',
        max_length=7,
        validators=[RegexValidator(r'^#[0-9a-fA-F]{6}$', 'Enter a color as in #d4ed92.')],
    )
    currency = models.OneToOneField('currencies.Currency', on_delete=models.CASCADE, related_name='featured')
    description = models.CharField(
        blank=True,
        help_text='A sentence or two below the headline. Without one the description of the currency is shown.',
        max_length=200,
    )
    headline = models.CharField(
        blank=True,
        help_text=(
            'As in "Your BNSI. A real bonsai." What follows the first sentence is shown in the accent color. '
            'Without a headline the ticker is shown.'
        ),
        max_length=60,
    )
    is_active = models.BooleanField(default=True, help_text='Shown on the currencies page.')
    link_label = models.CharField(
        blank=True, help_text='The text of a button that leads to "Link url", as in "Shop bonsai trees".', max_length=30
    )
    link_url = models.URLField(
        blank=True,
        help_text='Where the button leads, a page outside of the platform.',
        validators=[URLValidator(schemes=['http', 'https'])],
    )
    note = models.CharField(
        blank=True, help_text='Small print below the buttons, as in "Pickup only in Brooklyn, NY."', max_length=120
    )
    position = models.PositiveSmallIntegerField(default=0, help_text='Lower numbers are shown first.')

    class Meta:
        ordering = ('position', 'pk')
        verbose_name_plural = 'Featured currencies'

    def __str__(self):
        return f'{self.currency.ticker} (position {self.position})'

    def clean(self):
        super().clean()

        # A button needs both its text and where it leads
        if bool(self.link_label) != bool(self.link_url):
            field = 'link_url' if self.link_label else 'link_label'
            raise ValidationError({field: 'A button needs a label and a link.'})
