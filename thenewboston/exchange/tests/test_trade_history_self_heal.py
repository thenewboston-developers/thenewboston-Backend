from datetime import timedelta

import pytest
from django.utils import timezone

from thenewboston.exchange.business_logic.trade_history import update_trade_history
from thenewboston.exchange.models import AssetPair, TradeHistoryItem

from .test_trade_history_query_counts import create_history_item, create_trades


@pytest.mark.django_db
@pytest.mark.usefixtures('yyy_mint')
def test_update_trade_history_gives_an_item_to_a_traded_pair_without_one(
    api_client, bucky, tnb_currency, yyy_currency, zzz_currency
):
    now = timezone.now()
    # The last trade is far older than the period the update looks back, and the pair never got an item
    forgotten_pair = AssetPair.objects.create(primary_currency=yyy_currency, secondary_currency=tnb_currency)
    create_trades(forgotten_pair, bucky, [(now - timedelta(days=400), 8, 3), (now - timedelta(days=300), 10, 2)])
    known_pair = AssetPair.objects.create(primary_currency=zzz_currency, secondary_currency=tnb_currency)
    create_trades(known_pair, bucky, [(now - timedelta(days=200), 4, 1)])
    known_item = create_history_item(known_pair)
    # A pair that was never traded still has no price
    AssetPair.objects.create(primary_currency=tnb_currency, secondary_currency=zzz_currency)

    update_trade_history()

    items = {item.asset_pair_id: item for item in TradeHistoryItem.objects.all()}
    assert set(items) == {forgotten_pair.id, known_pair.id}
    assert items[forgotten_pair.id].price == 10
    assert items[forgotten_pair.id].market_cap == 10 * 200_000
    assert items[known_pair.id].pk == known_item.pk
    assert items[known_pair.id].price == 4

    response = api_client.get(f'/api/currencies/{yyy_currency.id}')
    assert response.status_code == 200
    assert response.json()['price'] == 10
