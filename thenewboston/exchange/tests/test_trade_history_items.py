from model_bakery import baker

from thenewboston.exchange.models import AssetPair, TradeHistoryItem


def test_ties_fall_back_to_the_pair_name_so_every_request_agrees(api_client, tnb_currency, yyy_currency, zzz_currency):
    # Created out of name order, all at one price and with the same first currency for two of them
    for primary, secondary in (
        (zzz_currency, yyy_currency),
        (tnb_currency, zzz_currency),
        (tnb_currency, yyy_currency),
    ):
        baker.make(
            TradeHistoryItem,
            asset_pair=AssetPair.objects.create(primary_currency=primary, secondary_currency=secondary),
            change_1h=0,
            change_24h=0,
            change_7d=0,
            market_cap=0,
            price=5,
            volume_24h=0,
        )

    def pairs(ordering):
        response = api_client.get('/api/trade-history-items', {'ordering': ordering})
        assert response.status_code == 200
        return [
            f'{item["asset_pair"]["primary_currency"]["ticker"]}/{item["asset_pair"]["secondary_currency"]["ticker"]}'
            for item in response.json()['results']
        ]

    assert pairs('price') == pairs('-price') == ['TNB/YYY', 'TNB/ZZZ', 'ZZZ/YYY']
    assert pairs('asset_pair__primary_currency__ticker') == ['TNB/YYY', 'TNB/ZZZ', 'ZZZ/YYY']
    # The requested direction still leads: only rows that tie on it fall back to the name
    assert pairs('-asset_pair__primary_currency__ticker') == ['ZZZ/YYY', 'TNB/YYY', 'TNB/ZZZ']
