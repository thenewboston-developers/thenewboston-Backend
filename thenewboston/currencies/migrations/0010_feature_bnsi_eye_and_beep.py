from django.db import migrations

# The currencies the showcase of the currencies page opens with. From here on they are managed in the admin
FEATURED_CURRENCIES = (
    {
        'accent_color': '#d4ed92',
        'description': (
            'Buy real bonsai trees with BNSI at thenewbonsai. Find a tree you love and make it part of your world.'
        ),
        'headline': 'Your BNSI. A real bonsai.',
        'link_label': 'Shop bonsai trees',
        'link_url': 'https://thenewbonsai.com/shop',
        'note': 'Contact the owner to purchase. Pickup only in Brooklyn, NY.',
        'ticker': 'BNSI',
    },
    {
        'accent_color': '#c4b5fd',
        'description': (
            'A meme token inspired by the Third Eye symbol of insight and awareness. '
            'Humor, community and purpose in a noisy crypto space.'
        ),
        'headline': 'See through the chaos. Meme with meaning.',
        'ticker': 'EYE',
    },
    {
        'accent_color': '#7de8d6',
        'description': (
            'Tip it when a post helps you, teaches you, or makes you smile. A happy little beep of thanks from pip.'
        ),
        'headline': 'Say thanks. Send a BEEP.',
        'ticker': 'BEEP',
    },
)


def feature_currencies(apps, schema_editor):
    Currency = apps.get_model('currencies', 'Currency')
    FeaturedCurrency = apps.get_model('currencies', 'FeaturedCurrency')

    for position, values in enumerate(FEATURED_CURRENCIES, start=1):
        values = dict(values)
        # A database without the currency (a new installation, the tests) simply has one currency less on show
        currency = Currency.objects.filter(ticker=values.pop('ticker')).first()
        if not currency:
            continue

        FeaturedCurrency.objects.get_or_create(currency=currency, defaults={**values, 'position': position})


class Migration(migrations.Migration):
    dependencies = [
        ('currencies', '0009_featuredcurrency'),
    ]

    operations = [
        migrations.RunPython(feature_currencies, migrations.RunPython.noop),
    ]
