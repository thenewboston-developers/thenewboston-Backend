"""One trade the first read-back of the country records counted twice.

When a citizen bought for their country from a player of another country, the buyer's record read `bought 5 coal for
the country from alice` and the seller's country read `bought 5 coal from alice`. The read-back in 0017 took the
second entry for a trade of its own: a personal purchase made in the seller's country. That left two trades where
there was one, and the seller in the buyer's country. The second entry is folded back into the first here: it says
which country the seller belonged to. Trades logged as they happened carry their listing and are not touched.
"""

from datetime import timedelta

from django.db import migrations, models

SAME_TRADE = timedelta(seconds=5)


def merge(apps, schema_editor):
    MarketTrade = apps.get_model('tribes', 'MarketTrade')
    read_back = MarketTrade.objects.filter(listing_id=None)
    country_purchases = read_back.filter(
        buyer_account='tribe', seller_account='personal', seller_tribe_id=models.F('buyer_tribe_id')
    )
    for trade in country_purchases.order_by('pk').iterator():
        twin = (
            read_back.filter(
                tournament_id=trade.tournament_id,
                pk__gt=trade.pk,
                item=trade.item,
                quantity=trade.quantity,
                price=trade.price,
                buyer_id=trade.buyer_id,
                buyer_account='personal',
                seller_id=trade.seller_id,
                seller_account='personal',
                seller_tribe_id=models.F('buyer_tribe_id'),
                created_at__gte=trade.created_at,
                created_at__lt=trade.created_at + SAME_TRADE,
            )
            .exclude(buyer_tribe_id=trade.buyer_tribe_id)
            .order_by('pk')
            .first()
        )
        if twin is None:
            continue
        trade.seller_tribe_id = twin.buyer_tribe_id
        trade.save(update_fields=['seller_tribe_id'])
        twin.delete()


class Migration(migrations.Migration):
    dependencies = [('tribes', '0017_market_trades')]

    operations = [migrations.RunPython(merge, migrations.RunPython.noop)]
