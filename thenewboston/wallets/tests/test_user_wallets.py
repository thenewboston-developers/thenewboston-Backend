import pytest
from model_bakery import baker

from thenewboston.exchange.models import AssetPair


def read_wallets(api_client, user):
    response = api_client.get(f'/api/user-wallets/{user.id}')
    assert response.status_code == 200
    return {wallet['currency']['ticker']: wallet for wallet in response.json()}


@pytest.mark.django_db
def test_wallets_of_a_member_show_the_figures_of_their_currencies(
    api_client, authenticated_api_client, bucky, tnb_currency
):
    member = baker.make('users.User')
    moon = baker.make('currencies.Currency', domain=None, logo=None, owner=member, ticker='MOON')
    wave = baker.make('currencies.Currency', domain=None, logo=None, ticker='WAVE')
    moon_pair = AssetPair.objects.create(primary_currency=moon, secondary_currency=tnb_currency)
    baker.make('exchange.TradeHistoryItem', asset_pair=moon_pair, price=7)
    for amount in (100, 250):
        baker.make('currencies.Mint', amount=amount, currency=moon, owner=member)

    baker.make('wallets.Wallet', balance=40, currency=moon, owner=member)
    baker.make('wallets.Wallet', balance=300, currency=moon)
    baker.make('wallets.Wallet', balance=12, currency=moon, owner=bucky)
    # A wallet that was emptied no longer counts as a holder
    baker.make('wallets.Wallet', balance=0, currency=moon)
    baker.make('wallets.Wallet', balance=5, currency=wave, owner=member)
    # A wallet of the member that was emptied is not listed
    baker.make('wallets.Wallet', balance=0, currency=tnb_currency, owner=member)

    wallets = read_wallets(authenticated_api_client, member)

    assert list(wallets) == ['MOON', 'WAVE']
    assert {key: wallets['MOON'][key] for key in ('balance', 'is_owner', 'rank', 'total_users')} == {
        'balance': 40,
        'is_owner': True,
        'rank': 2,
        'total_users': 3,
    }
    assert {
        key: wallets['MOON']['currency'][key]
        for key in ('asset_pair_id', 'holder_count', 'price', 'total_minted', 'user_balance')
    } == {
        'asset_pair_id': moon_pair.id,
        'holder_count': 3,
        'price': 7,
        'total_minted': 350,
        # What the member who is asking holds, not the member whose wallets these are
        'user_balance': 12,
    }
    assert wallets['MOON']['currency']['owner']['id'] == member.id

    # Never traded and never minted, and the member who is asking has none of it
    assert {key: wallets['WAVE'][key] for key in ('balance', 'is_owner', 'rank', 'total_users')} == {
        'balance': 5,
        'is_owner': False,
        'rank': 1,
        'total_users': 1,
    }
    assert {
        key: wallets['WAVE']['currency'][key]
        for key in ('asset_pair_id', 'holder_count', 'price', 'total_minted', 'user_balance')
    } == {'asset_pair_id': None, 'holder_count': 1, 'price': None, 'total_minted': 0, 'user_balance': None}

    # A visitor gets the same figures, without a balance of their own
    wallets = read_wallets(api_client, member)
    assert wallets['MOON']['currency']['price'] == 7
    assert wallets['MOON']['currency']['user_balance'] is None


@pytest.mark.django_db
def test_wallets_of_an_unknown_member_are_not_found(api_client):
    response = api_client.get('/api/user-wallets/999999')

    assert response.status_code == 404
